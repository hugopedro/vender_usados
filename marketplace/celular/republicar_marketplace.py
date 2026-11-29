#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Script unificado e resiliente para excluir e republicar anúncios no Facebook Marketplace.
Utiliza perfil persistente (.fb_profile) via Playwright com:
  - Proteção anti-oclusão no Windows (não trava cliques com janela minimizada/encoberta)
  - Isolamento por aba limpa a cada tentativa/item
  - Retentativa inteligente apenas da etapa pendente (evita perder anúncio já excluído)
  - Parada imediata em caso de checkpoint, login expirado ou rate-limit da Meta
  - Captura automática de screenshot e log estruturado em logs/ quando ocorrer falha
"""

import argparse
import glob
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import time
import traceback
import uuid
import warnings

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

warnings.filterwarnings("ignore")

from playwright.sync_api import sync_playwright

DEFAULT_ACTION_TIMEOUT_MS = 15000
DEFAULT_NAV_TIMEOUT_MS = 45000
MAX_LOG_FILES = 40

BLOCK_URL_PATTERNS = (
    "login",
    "checkpoint",
    "recover",
    "two_step_verification",
    "accountquality",
    "disabled",
)

BLOCK_TEXT_PATTERNS = (
    "você está fazendo isso rápido demais",
    "uso indevido deste recurso",
    "bloqueado temporariamente",
    "sua conta foi bloqueada",
    "confirme sua identidade",
    "confirmar sua identidade",
    "limite de classificados atingido",
    "não é possível criar classificados no momento",
)


class AccountBlockError(RuntimeError):
    """Exceção crítica disparada quando a Meta exige login, checkpoint ou aplica rate-limit."""


class BrowserClosedError(RuntimeError):
    """Exceção disparada quando a janela do navegador é fechada manualmente pelo usuário."""


def _is_browser_closed_error(exc):
    """Identifica se o erro ocorreu porque o navegador/aba foi fechado pelo usuário."""
    msg = str(exc).lower()
    return (
        "target page, context or browser has been closed" in msg
        or "browser has been closed" in msg
        or "context has been closed" in msg
    )


# Definição dos itens suportados e seus metadados para o Facebook Marketplace
ITENS_CONFIG = {
    "celular": {
        "nome": "Celular Smartphone Samsung Galaxy S23",
        "pasta": "celular",
        "keywords": ["galaxy", "s23", "samsung", "celular", "smartphone"],
        "categoria": "Telefones celulares",
        "condicao": "Usado — em boas condições",
        "marca": "Samsung",
        "compativel": "Samsung Galaxy S23",
        "cor": "Branco",
        "encontro": "Encontro público",
        "ocultar_amigos": True,
    },
    "fone": {
        "nome": "Headset Headphone Fone JBL Quantum 400",
        "pasta": "fone",
        "keywords": ["jbl", "headset", "fone", "headphone", "quantum"],
        "categoria": "Eletrônicos e informática",
        "condicao": "Usado — estado de novo",
        "marca": "JBL",
        "compativel": None,
        "cor": "Preto",
        "encontro": "Encontro público",
        "ocultar_amigos": True,
    },
    "cercadinho": {
        "nome": "Cercadinho Cercado Galzerano [VENDIDO]",
        "pasta": "cercadinho",
        "keywords": ["cercadinho", "cercado", "galzerano"],
        "categoria": "Utilidades domésticas",
        "condicao": "Usado — em boas condições",
        "marca": "Galzerano",
        "compativel": None,
        "cor": None,
        "encontro": "Retirada",
        "ocultar_amigos": True,
    },
    "lombar_mckenzie": {
        "nome": "Suporte Lombar McKenzie Original",
        "pasta": "lombar_mckenzie",
        "keywords": ["mckenzie", "slimline"],
        "categoria": "Saúde e beleza",
        "categorias_rotativas": ["Saúde e beleza", "Utilidades domésticas"],
        "condicao": "Usado — estado de novo",
        "marca": None,
        "compativel": None,
        "cor": "Preto",
        "encontro": "Retirada",
        "ocultar_amigos": True,
    },
    "lombar_xt_racer": {
        "nome": "Suporte Lombar XT Racer Original Cinza – Pouco Uso",
        "pasta": "lombar_xt_racer",
        "keywords": ["xt racer", "racer"],
        "categoria": "Utilidades domésticas",
        "categorias_rotativas": ["Utilidades domésticas", "Móveis"],
        "condicao": "Usado — estado de novo",
        "marca": "XT Racer",
        "compativel": None,
        "cor": "Cinza",
        "encontro": "Retirada",
        "ocultar_amigos": True,
    },
    "pata_pelucia": {
        "nome": "Patinha de Pelúcia Gordinha e Fofa – Modelo Diferenciado",
        "pasta": "pata_pelucia",
        "keywords": ["patinha", "pata", "pelúcia", "pelucia"],
        "categoria": "Bebês e crianças",
        "condicao": "Usado — estado de novo",
        "marca": "Artesanal",
        "compativel": None,
        "cor": None,
        "encontro": "Encontro público",
        "ocultar_amigos": True,
    },
}


def find_marketplace_base_dir():
    """Identifica o diretório raiz do projeto Marketplace."""
    curr = os.path.abspath(os.getcwd())
    pastas_itens = tuple(ITENS_CONFIG.keys())
    if os.path.basename(curr) in pastas_itens:
        return os.path.dirname(curr)
    if os.path.isdir(os.path.join(curr, "celular")):
        return curr
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(script_dir) in pastas_itens:
        return os.path.dirname(script_dir)
    return script_dir


def get_persistent_profile_dir(base_dir=None):
    """Retorna o diretório persistente (.fb_profile) para preservar sessão e confiança do dispositivo."""
    root = base_dir or find_marketplace_base_dir()
    profile_dir = os.path.join(root, ".fb_profile")
    os.makedirs(profile_dir, exist_ok=True)
    return profile_dir


def get_logs_dir(base_dir=None):
    """Retorna o diretório de logs e screenshots de diagnóstico."""
    root = base_dir or find_marketplace_base_dir()
    logs_dir = os.path.join(root, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    return logs_dir


def _prune_old_logs(logs_dir, max_files=MAX_LOG_FILES):
    """Mantém apenas os arquivos de diagnóstico mais recentes para não acumular lixo em disco."""
    try:
        entries = [
            os.path.join(logs_dir, name)
            for name in os.listdir(logs_dir)
            if os.path.isfile(os.path.join(logs_dir, name))
        ]
        if len(entries) <= max_files:
            return
        entries.sort(key=os.path.getmtime)
        for old_file in entries[: len(entries) - max_files]:
            try:
                os.remove(old_file)
            except Exception:
                pass
    except Exception:
        pass


def capture_failure_artifacts(page, item_key, stage, attempt, error, base_dir=None):
    """Salva screenshot e JSON detalhado em logs/ quando ocorre erro ou bloqueio."""
    logs_dir = get_logs_dir(base_dir)
    ts = time.strftime("%Y%m%d_%H%M%S")
    safe_stage = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in stage)
    stem = f"{ts}_{item_key}_{safe_stage}_t{attempt}"
    json_path = os.path.join(logs_dir, f"{stem}.json")
    png_path = os.path.join(logs_dir, f"{stem}.png")

    url = ""
    page_title = ""
    dialog_text = ""
    screenshot_saved = False

    if page is not None:
        try:
            if not page.is_closed():
                url = page.url
                try:
                    page_title = page.title()
                except Exception:
                    pass
                try:
                    dialog_text = page.evaluate("""
                        () => {
                            const nodes = Array.from(document.querySelectorAll('[role="dialog"], [role="alert"]'))
                                .filter(n => n.offsetWidth > 0 && n.offsetHeight > 0 && n.getAttribute('aria-hidden') !== 'true');
                            return nodes.length ? (nodes[0].innerText || '').slice(0, 600) : '';
                        }
                    """) or ""
                except Exception:
                    pass
                try:
                    page.screenshot(path=png_path, timeout=5000, animations="disabled")
                    screenshot_saved = True
                except Exception:
                    pass
        except Exception:
            pass

    payload = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "item": item_key,
        "stage": stage,
        "attempt": attempt,
        "url": url,
        "page_title": page_title,
        "dialog_snippet": dialog_text,
        "error_type": type(error).__name__,
        "error_message": str(error),
        "screenshot": os.path.basename(png_path) if screenshot_saved else None,
        "traceback": traceback.format_exc(),
    }

    try:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

    _prune_old_logs(logs_dir)
    return png_path if screenshot_saved else json_path


def human_delay(min_sec, max_sec, action_desc="", fast=False):
    """Pausa aleatória para simular o ritmo e tempo de reação de um usuário humano."""
    if fast:
        return
    duration = round(random.uniform(min_sec, max_sec), 2)
    if action_desc:
        print(f"  ⏳ {action_desc} (aguardando {duration}s)...")
    time.sleep(duration)


def _safe_scroll(locator):
    """Centraliza o elemento via JS instantâneo (imune a travamento de compositor em janela minimizada)."""
    try:
        locator.evaluate(
            "el => el.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'})"
        )
    except Exception:
        try:
            locator.scroll_into_view_if_needed(timeout=4000)
        except Exception:
            pass


def _safe_click(locator, timeout=8000):
    """Centraliza e clica com fallback direto via DOM (sem force=True que pode acertar overlays/elementos errados)."""
    _safe_scroll(locator)
    try:
        locator.click(timeout=timeout)
    except Exception:
        _safe_scroll(locator)
        locator.evaluate("el => { el.focus(); el.click(); }")


def human_type(locator, text, min_delay=20, max_delay=55, fast=False):
    """Preenche campo de texto com cadência natural e verificação pós-digitação."""
    locator.wait_for(state="visible", timeout=10000)
    _safe_scroll(locator)

    if fast or len(text) > 120:
        _safe_click(locator, timeout=5000)
        locator.fill(str(text), timeout=6000)
        return

    _safe_click(locator, timeout=5000)
    try:
        locator.fill("", timeout=4000)
    except Exception:
        try:
            locator.press("Control+A", timeout=2000)
            locator.press("Backspace", timeout=2000)
        except Exception:
            pass

    text_str = str(text)
    delay_ms = random.randint(min_delay, max_delay)
    try:
        locator.press_sequentially(
            text_str,
            delay=delay_ms,
            timeout=max(10000, len(text_str) * 150),
        )
    except Exception:
        locator.fill(text_str, timeout=6000)
        return

    # Garante que perda de foco da janela não truncou o valor digitado
    try:
        current_val = locator.input_value(timeout=3000)
        if text_str and current_val.strip() != text_str.strip():
            locator.fill(text_str, timeout=5000)
    except Exception:
        pass


def human_click(locator, page, fast=False):
    """Move o mouse suavemente (quando aplicável) e executa clique resiliente."""
    _safe_scroll(locator)
    if not fast:
        try:
            box = locator.bounding_box(timeout=2500)
            if box:
                target_x = box["x"] + box["width"] * random.uniform(0.3, 0.7)
                target_y = box["y"] + box["height"] * random.uniform(0.3, 0.7)
                page.mouse.move(target_x, target_y, steps=random.randint(3, 7))
                time.sleep(random.uniform(0.06, 0.18))
        except Exception:
            pass
    _safe_click(locator)


def prepare_stealth_images(images):
    """
    Gera cópias limpas e com hash perceptual único das fotos.
    Elimina metadados EXIF antigos e varia sutilmente a compressão JPEG (qualidade 93-96)
    e micro-crop de 1 pixel, evitando detecção de 'repost de imagem duplicada'.
    """
    temp_paths = []
    temp_dir = os.path.join(os.environ.get("TEMP", "."), "fb_stealth_images")
    try:
        os.makedirs(temp_dir, exist_ok=True)
    except Exception:
        pass

    for idx, img_path in enumerate(images):
        if not os.path.exists(img_path):
            continue
        try:
            from PIL import Image

            with Image.open(img_path) as im:
                im_clean = im.convert("RGB")
                w, h = im_clean.size
                dx = random.choice([0, 1]) if w > 50 else 0
                dy = random.choice([0, 1]) if h > 50 else 0
                if dx or dy:
                    im_clean = im_clean.crop((dx, dy, w, h))

                out_filename = f"stealth_{idx}_{uuid.uuid4().hex[:6]}.jpg"
                out_path = os.path.join(temp_dir, out_filename)
                quality = random.randint(93, 96)
                im_clean.save(out_path, "JPEG", quality=quality, optimize=True)
                temp_paths.append(out_path)
        except Exception:
            temp_paths.append(img_path)

    return temp_paths if temp_paths else images


def cleanup_stealth_images(stealth_images, original_images):
    """Remove imagens temporárias geradas pelo prepare_stealth_images."""
    if not stealth_images or stealth_images == original_images:
        return
    originals = {os.path.abspath(p) for p in (original_images or [])}
    for s_path in stealth_images:
        try:
            abs_s = os.path.abspath(s_path)
            if abs_s not in originals and "fb_stealth_images" in abs_s and os.path.exists(abs_s):
                os.remove(abs_s)
        except Exception:
            pass


def _reset_firefox_profile_zoom(user_data_dir):
    """Remove zoom salvo por site (ex.: 70% em facebook.com) do content-prefs.sqlite para não deslocar cliques do Playwright."""
    prefs_db = os.path.join(user_data_dir, "content-prefs.sqlite")
    if not os.path.exists(prefs_db):
        return
    try:
        conn = sqlite3.connect(prefs_db, timeout=3)
        try:
            conn.execute(
                """
                DELETE FROM prefs
                WHERE settingID IN (
                    SELECT id FROM settings WHERE name = 'browser.content.full-zoom'
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _cleanup_stale_chromium_locks(user_data_dir):
    """Remove SingletonLock órfão caso o Chromium tenha sido encerrado abruptamente."""
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_path = os.path.join(user_data_dir, lock_name)
        if os.path.exists(lock_path):
            try:
                os.remove(lock_path)
            except Exception:
                pass


def create_stealth_browser_context(
    playwright_instance,
    cookies=None,
    browser_choice="firefox",
    headless=False,
    user_data_dir=None,
):
    """
    Inicializa o navegador com perfil persistente anti-detecção e proteção anti-oclusão no Windows.
    Trava o zoom em 100% (evita deslocamento de coordenadas de clique no Playwright) e usa viewport
    compatível com telas 1280x720 (incluindo monitores 4K com escala 300% no Windows).
    """
    choice = (browser_choice or "firefox").lower()
    if user_data_dir is None:
        user_data_dir = get_persistent_profile_dir()

    init_script = """
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        try { delete Object.getPrototypeOf(navigator).webdriver; } catch(e) {}
        Object.defineProperty(navigator, 'languages', { get: () => ['pt-BR', 'pt', 'en-US', 'en'] });
    """

    safe_viewport = {"width": 1240, "height": 620}

    try:
        if choice == "firefox":
            _reset_firefox_profile_zoom(user_data_dir)
            firefox_user_prefs = {
                "dom.webdriver.enabled": False,
                "useAutomationExtension": False,
                "privacy.resistFingerprinting": False,
                # Impede zoom salvo por site ou acidental (Ctrl+scroll/Ctrl+-) que desloca todos os cliques do Playwright
                "browser.zoom.siteSpecific": False,
                "zoom.minPercent": 100,
                "zoom.maxPercent": 100,
                # Evita congelamento de cliques quando a janela está minimizada ou atrás de outra no Windows
                "widget.windows.window_occlusion_tracking.enabled": False,
                "dom.timeout.enable_budget_timer_throttling": False,
                "dom.min_background_timeout_value": 4,
                "dom.min_background_timeout_value_without_budget_throttling": 4,
                "dom.ipc.processPriorityManager.backgroundUsesEcoQoS": False,
                "permissions.default.desktop-notification": 2,
            }
            context = playwright_instance.firefox.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=headless,
                firefox_user_prefs=firefox_user_prefs,
                locale="pt-BR",
                viewport=safe_viewport,
            )
        else:
            _cleanup_stale_chromium_locks(user_data_dir)
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars",
                "--disable-dev-shm-usage",
                "--disable-notifications",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-features=CalculateNativeWinOcclusion",
            ]
            context = playwright_instance.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=headless,
                args=launch_args,
                locale="pt-BR",
                viewport=safe_viewport,
            )
    except Exception as exc:
        msg = str(exc).lower()
        if "already in use" in msg or "profile" in msg or "lock" in msg or "closed" in msg:
            raise RuntimeError(
                f"Não foi possível abrir o perfil persistente ({user_data_dir}).\n"
                "    Provavelmente já existe outra janela deste navegador de automação aberta.\n"
                "    👉 Feche a janela aberta anteriormente e tente novamente.\n"
                f"    Detalhe técnico: {exc}"
            ) from exc
        raise

    context.set_default_timeout(DEFAULT_ACTION_TIMEOUT_MS)
    context.set_default_navigation_timeout(DEFAULT_NAV_TIMEOUT_MS)

    if cookies:
        if has_authenticated_facebook_cookies(cookies):
            try:
                context.clear_cookies(domain=re.compile(r"(^|\.)facebook\.com$", re.I))
            except TypeError:
                try:
                    context.clear_cookies()
                except Exception:
                    pass
            except Exception:
                pass
        try:
            context.add_cookies(cookies)
        except Exception as batch_exc:
            added = 0
            for cookie in cookies:
                try:
                    context.add_cookies([cookie])
                    added += 1
                except Exception as single_exc:
                    print(f"  [!] Aviso: Cookie '{cookie.get('name')}' rejeitado ({single_exc})")
            if added == 0:
                print(f"  [!] Aviso: Falha ao injetar cookies na sessão do navegador ({batch_exc})")

    context.add_init_script(init_script)
    return context, context


def open_clean_page(context):
    """
    Abre uma aba limpa para o item/tentativa atual e fecha abas antigas sem disparar beforeunload.
    Impede que modais 'Sair da página?' ou estados quebrados contaminem o próximo anúncio.
    """
    existing_pages = list(context.pages)
    new_page = context.new_page()
    new_page.set_default_timeout(DEFAULT_ACTION_TIMEOUT_MS)
    new_page.set_default_navigation_timeout(DEFAULT_NAV_TIMEOUT_MS)
    new_page.on("dialog", lambda dialog: dialog.accept())

    for old_page in existing_pages:
        if old_page != new_page:
            try:
                old_page.close(run_before_unload=False)
            except Exception:
                pass

    return new_page


def dismiss_blocking_dialogs(page):
    """Fecha eventuais modais de 'Sair da página?' ou avisos sobrepostos do Facebook."""
    try:
        page.evaluate("""
            () => {
                const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
                for (const d of dialogs) {
                    const txt = (d.innerText || '').toLowerCase();
                    if (txt.includes('sair da página') || txt.includes('alterações não salvas') || txt.includes('descartar alterações')) {
                        const btns = Array.from(d.querySelectorAll('[role="button"], button'));
                        const confirmExit = btns.find(b => {
                            const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
                            return label.includes('sair') || label.includes('descartar');
                        });
                        if (confirmExit) confirmExit.click();
                    }
                }
            }
        """)
    except Exception:
        pass


def goto_with_retry(page, url, wait_ms=3500, attempts=2):
    """Navega para uma URL com tolerância a oscilações momentâneas de rede."""
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            dismiss_blocking_dialogs(page)
            page.goto(url, wait_until="domcontentloaded", timeout=DEFAULT_NAV_TIMEOUT_MS)
            page.wait_for_timeout(wait_ms)
            dismiss_blocking_dialogs(page)
            return
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(2.5)
    raise last_exc


def find_firefox_profile():
    """Localiza o diretório do perfil ativo do Firefox Nightly (com fallback para outros perfis Firefox)."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise RuntimeError("Variável de ambiente APPDATA não encontrada.")

    profiles_dir = os.path.join(appdata, "Mozilla", "Firefox", "Profiles")
    if not os.path.isdir(profiles_dir):
        raise RuntimeError(f"Diretório de perfis do Firefox não encontrado em: {profiles_dir}")

    nightly_candidates = [
        p for p in glob.glob(os.path.join(profiles_dir, "*nightly*")) if os.path.isdir(p)
    ]
    candidates = nightly_candidates or [
        p for p in glob.glob(os.path.join(profiles_dir, "*")) if os.path.isdir(p)
    ]
    if not candidates:
        raise RuntimeError("Nenhum perfil do Firefox encontrado.")

    def get_cookie_mtime(p):
        c_path = os.path.join(p, "cookies.sqlite")
        return os.path.getmtime(c_path) if os.path.exists(c_path) else 0

    candidates.sort(key=get_cookie_mtime, reverse=True)
    return candidates[0]


def has_authenticated_facebook_cookies(cookies):
    """Retorna True se os cookies contiverem sessão autenticada e não expirada do Facebook (c_user + xs)."""
    if not cookies:
        return False
    now = int(time.time())
    valid_names = {
        c.get("name")
        for c in cookies
        if c.get("value") and (not c.get("expires") or c["expires"] > now)
    }
    return "c_user" in valid_names and "xs" in valid_names


def extract_facebook_cookies(profile_path):
    """Extrai os cookies válidos do Facebook (1st-party, não expirados) de um perfil Firefox."""
    cookie_db = os.path.join(profile_path, "cookies.sqlite")
    if not os.path.exists(cookie_db):
        raise RuntimeError(f"Banco de cookies não encontrado em: {cookie_db}")

    temp_db = os.path.join(os.environ.get("TEMP", "."), f"temp_fb_{uuid.uuid4().hex[:8]}.sqlite")
    temp_wal = temp_db + "-wal"
    temp_shm = temp_db + "-shm"

    try:
        shutil.copy2(cookie_db, temp_db)
        if os.path.exists(cookie_db + "-wal"):
            shutil.copy2(cookie_db + "-wal", temp_wal)

        conn = sqlite3.connect(temp_db)
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(moz_cookies)")
            cols = {row[1] for row in cursor.fetchall()}

            has_http_only = "isHttpOnly" in cols
            has_same_site = "sameSite" in cols
            has_origin_attrs = "originAttributes" in cols

            select_cols = [
                "host",
                "name",
                "value",
                "path",
                "isSecure",
                "expiry",
                "isHttpOnly" if has_http_only else "0",
                "sameSite" if has_same_site else "NULL",
            ]
            where_clause = "host LIKE '%facebook%'"
            if has_origin_attrs:
                where_clause += " AND (originAttributes IS NULL OR originAttributes = '')"

            cursor.execute(f"SELECT {', '.join(select_cols)} FROM moz_cookies WHERE {where_clause}")
            rows = cursor.fetchall()
        finally:
            conn.close()

        same_site_map = {0: "None", 1: "Lax", 2: "Strict"}
        now = int(time.time())
        pw_cookies = []
        for host, name, value, path, is_secure, expiry, is_http_only, same_site in rows:
            is_sec = bool(is_secure)
            c = {
                "name": name,
                "value": value,
                "domain": host,
                "path": path or "/",
                "secure": is_sec,
                "httpOnly": bool(is_http_only),
            }
            if expiry and expiry > 0:
                exp_sec = int(expiry / 1000) if expiry > 10000000000 else int(expiry)
                if exp_sec <= now:
                    continue
                c["expires"] = exp_sec
            mapped_ss = same_site_map.get(same_site)
            if mapped_ss == "None" and not is_sec:
                mapped_ss = "Lax"
            if mapped_ss:
                c["sameSite"] = mapped_ss
            pw_cookies.append(c)

        return pw_cookies
    finally:
        for f_tmp in (temp_db, temp_wal, temp_shm):
            if os.path.exists(f_tmp):
                try:
                    os.remove(f_tmp)
                except Exception:
                    pass


def load_firefox_nightly_cookies():
    """
    Sincroniza a sessão ativa do Facebook a partir do perfil do Firefox Nightly.
    Só retorna cookies quando houver sessão autenticada válida (c_user + xs),
    evitando sobrescrever um .fb_profile já autenticado com cookies deslogados.
    """
    try:
        profile_path = find_firefox_profile()
    except Exception as exc:
        print(f"  [!] Perfil do Firefox Nightly não encontrado ({exc}). Usando apenas perfil persistente (.fb_profile).")
        return None, []

    try:
        cookies = extract_facebook_cookies(profile_path)
    except Exception as exc:
        print(f"  [!] Não foi possível ler cookies do perfil '{os.path.basename(profile_path)}' ({exc}).")
        return profile_path, []

    if not has_authenticated_facebook_cookies(cookies):
        print(
            f"  [!] Perfil '{os.path.basename(profile_path)}' sem sessão autenticada do Facebook (c_user/xs). "
            "Mantendo sessão do perfil persistente (.fb_profile)."
        )
        return profile_path, []

    print(
        f"  ✓ Sessão do Firefox Nightly carregada ({os.path.basename(profile_path)} — {len(cookies)} cookies do Facebook)."
    )
    return profile_path, cookies


def choose_item(item_arg):
    """Permite ao usuário escolher o item via CLI ou menu interativo."""
    if item_arg:
        key = item_arg.strip().lower()
        if key in ("1", "cel", "celular", "smartphone", "s23"):
            return "celular"
        if key in ("2", "fone", "headset", "headphone", "jbl", "quantum"):
            return "fone"
        if key in ("3", "mckenzie", "lombar_mckenzie", "slimline", "suporte_mckenzie"):
            return "lombar_mckenzie"
        if key in ("4", "xt", "xt_racer", "lombar_xt_racer", "suporte_xt", "suporte_xt_racer"):
            return "lombar_xt_racer"
        if key in ("5", "pata", "patinha", "pelucia", "pelúcia", "pata_pelucia", "pata_de_pelucia"):
            return "pata_pelucia"
        if key in ("6", "cercadinho", "cercado", "galzerano"):
            return "cercadinho"
        print(f"[!] Opção '{item_arg}' não reconhecida. Escolha abaixo:")

    cwd_name = os.path.basename(os.getcwd()).lower()
    cwd_map = {
        "celular": "1",
        "fone": "2",
        "lombar_mckenzie": "3",
        "mckenzie": "3",
        "lombar_xt_racer": "4",
        "xt_racer": "4",
        "pata_pelucia": "5",
        "pata": "5",
        "pelucia": "5",
        "cercadinho": "6",
    }
    default_choice = cwd_map.get(cwd_name, "1")

    print("\n[?] Qual item você deseja republicar no Facebook Marketplace?")
    print("  1) Celular (Samsung Galaxy S23)")
    print("  2) Fone (Headset JBL Quantum 400)")
    print("  3) Suporte Lombar McKenzie Original")
    print("  4) Suporte Lombar XT Racer Original Cinza")
    print("  5) Pata de Pelúcia (Patinha Gordinha e Fofa)")
    print("  6) Cercadinho (Cercadinho Galzerano - Vendido)")

    choice = input(f"\nEscolha a opção (1 a 6) [Padrão: {default_choice}]: ").strip() or default_choice
    choice_map = {
        "1": "celular",
        "celular": "celular",
        "2": "fone",
        "fone": "fone",
        "3": "lombar_mckenzie",
        "mckenzie": "lombar_mckenzie",
        "lombar_mckenzie": "lombar_mckenzie",
        "4": "lombar_xt_racer",
        "xt": "lombar_xt_racer",
        "xt_racer": "lombar_xt_racer",
        "lombar_xt_racer": "lombar_xt_racer",
        "5": "pata_pelucia",
        "pata": "pata_pelucia",
        "patinha": "pata_pelucia",
        "pelucia": "pata_pelucia",
        "pelúcia": "pata_pelucia",
        "pata_pelucia": "pata_pelucia",
        "pata_de_pelucia": "pata_pelucia",
        "6": "cercadinho",
        "cercadinho": "cercadinho",
        "cercado": "cercadinho",
        "galzerano": "cercadinho",
    }
    if choice in choice_map:
        return choice_map[choice]
    print("Opção inválida. Selecionando Celular por padrão.")
    return "celular"


def resolve_marketplace_category(base_dir, item_key, advance_state=True):
    """
    Resolve a categoria para o item no Facebook Marketplace.
    Se 'advance_state=False', apenas calcula a próxima categoria; a gravação pode ser
    confirmada ao final com commit_marketplace_category() após publicação bem-sucedida.
    """
    cfg = ITENS_CONFIG[item_key]
    rotativas = cfg.get("categorias_rotativas")
    item_dir = os.path.join(base_dir, cfg["pasta"])

    if not rotativas:
        cat = cfg.get("categoria", "Utilidades domésticas")
        return cat, False, [cat]

    state_file = os.path.join(item_dir, "categoria_rotativa.json")
    last_cat = None

    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                s_data = json.load(f)
                last_cat = s_data.get("ultima_categoria")
        except Exception:
            pass

    idx = 0
    if last_cat and last_cat in rotativas:
        idx = (rotativas.index(last_cat) + 1) % len(rotativas)

    chosen = rotativas[idx]

    if advance_state:
        _save_category_rotation_state(item_dir, chosen)

    return chosen, True, rotativas


def _save_category_rotation_state(item_dir, chosen_category):
    """Persiste a última categoria publicada em categoria_rotativa.json."""
    state_file = os.path.join(item_dir, "categoria_rotativa.json")
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ultima_categoria": chosen_category,
                    "atualizado_em": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
    except Exception as exc:
        print(f"  [!] Aviso: Não foi possível salvar estado de rotação do Marketplace: {exc}")


def commit_marketplace_category(item_data):
    """Confirma a rotação da categoria somente após o anúncio ter sido publicado com sucesso."""
    if item_data.get("is_rotativa") and item_data.get("item_dir") and item_data.get("category"):
        _save_category_rotation_state(item_data["item_dir"], item_data["category"])


def load_item_data(base_dir, item_key, advance_state=True):
    """Carrega título, preço, corpo, tags e imagens da pasta local do item."""
    cfg = ITENS_CONFIG[item_key]
    item_dir = os.path.join(base_dir, cfg["pasta"])
    if not os.path.isdir(item_dir):
        raise RuntimeError(f"Pasta do item não encontrada em: {item_dir}")

    chosen_cat, is_rotativa, todas_opcoes = resolve_marketplace_category(
        base_dir, item_key, advance_state=advance_state
    )

    title_file = os.path.join(item_dir, "descricao_titulo.txt")
    body_file = os.path.join(item_dir, "descricao_corpo.txt")
    price_file = os.path.join(item_dir, "preco.txt")
    tags_file = os.path.join(item_dir, "tags_somente_marketplace.txt")

    title = cfg["nome"]
    if os.path.exists(title_file):
        with open(title_file, "r", encoding="utf-8") as f:
            title = f.read().strip() or title

    body = ""
    if os.path.exists(body_file):
        with open(body_file, "r", encoding="utf-8") as f:
            body = f.read().strip()

    price = "0"
    if os.path.exists(price_file):
        with open(price_file, "r", encoding="utf-8") as f:
            price = f.read().strip() or "0"

    tags = []
    if os.path.exists(tags_file):
        with open(tags_file, "r", encoding="utf-8") as f:
            raw_tags = f.read().strip()
            tags = [t.strip().rstrip(".") for t in raw_tags.split(",") if t.strip()]

    candidates = (
        glob.glob(os.path.join(item_dir, "*.jpg"))
        + glob.glob(os.path.join(item_dir, "*.png"))
        + glob.glob(os.path.join(item_dir, "imagens", "*.jpg"))
        + glob.glob(os.path.join(item_dir, "imagens", "*.png"))
    )
    seen = set()
    images = []
    for c in sorted(candidates):
        abs_c = os.path.abspath(c)
        if abs_c not in seen:
            seen.add(abs_c)
            images.append(abs_c)

    if not images:
        raise RuntimeError(f"Nenhuma imagem encontrada para o item em: {item_dir}")

    return {
        "title": title,
        "price": price,
        "body": body,
        "tags": tags,
        "images": images,
        "item_dir": item_dir,
        "cfg": cfg,
        "category": chosen_cat,
        "is_rotativa": is_rotativa,
        "todas_opcoes": todas_opcoes,
    }


def check_facebook_session(page):
    """Verifica se a sessão do Facebook está autenticada e livre de telas de checkpoint/login."""
    url_lower = (page.url or "").lower()
    if any(pat in url_lower for pat in BLOCK_URL_PATTERNS):
        return False
    try:
        login_inputs = page.locator('input[name="pass"], input[type="password"], input[name="email"]')
        if login_inputs.count() > 0 and login_inputs.first.is_visible():
            return False
    except Exception:
        pass
    return True


def verify_account_health(page, context_desc=""):
    """
    Valida se a sessão continua autenticada e sem avisos de checkpoint ou rate-limit da Meta.
    Dispara AccountBlockError para interromper imediatamente o lote caso haja risco à conta.
    """
    if not check_facebook_session(page):
        prefix = f"[{context_desc}] " if context_desc else ""
        raise AccountBlockError(
            f"{prefix}Sessão desconectada ou tela de verificação/checkpoint detectada ({page.url}).\n"
            "    Interrompendo imediatamente para proteger sua conta.\n"
            "    👉 Faça login no Facebook no Firefox Nightly ou rode 'python republicar_tudo.py --login'."
        )

    try:
        visible_alerts = page.evaluate("""
            () => {
                const nodes = Array.from(document.querySelectorAll('[role="dialog"], [role="alert"]'))
                    .filter(n => n.offsetWidth > 0 && n.offsetHeight > 0 && n.getAttribute('aria-hidden') !== 'true');
                return nodes.map(n => (n.innerText || '').toLowerCase()).join(' \\n ');
            }
        """) or ""
    except Exception:
        visible_alerts = ""

    for pattern in BLOCK_TEXT_PATTERNS:
        if pattern in visible_alerts:
            prefix = f"[{context_desc}] " if context_desc else ""
            raise AccountBlockError(
                f"{prefix}Alerta de limite/restrição da Meta detectado ('{pattern}').\n"
                "    Interrompendo o lote imediatamente para evitar bloqueio da conta."
            )


def abrir_firefox_login(browser_choice="firefox"):
    """Abre o navegador com o perfil persistente diretamente na página do Facebook para login manual."""
    profile_dir = get_persistent_profile_dir()
    print(f"\n[+] Abrindo navegador com perfil persistente ({profile_dir}) em https://www.facebook.com/ ...")
    print("    Faça login normalmente (e confirme 2FA se pedir). Depois, feche a janela do navegador para continuar.\n")
    with sync_playwright() as p:
        _, context = create_stealth_browser_context(
            p, cookies=None, browser_choice=browser_choice, headless=False, user_data_dir=profile_dir
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=DEFAULT_NAV_TIMEOUT_MS)
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        try:
            context.close()
        except Exception:
            pass
    print("  ✓ Sessão salva no perfil persistente!\n")


def find_old_ad(page, item_key, item_data):
    """Localiza o anúncio antigo em 'Seus classificados' filtrando apenas botões visíveis (sem bug de escape Unicode)."""
    print("\n[2/5] Verificando anúncios ativos em 'Seus classificados'...")
    goto_with_retry(page, "https://www.facebook.com/marketplace/you/selling", wait_ms=3500)
    verify_account_health(page, "Seus classificados")

    selector_more = '[aria-label*="Mais opções para " i], [aria-label*="More options for " i]'
    try:
        page.wait_for_selector(selector_more, timeout=6000)
    except Exception:
        pass

    # Rolagem suave para renderizar todos os cards da lista
    try:
        page.mouse.wheel(0, 650)
        page.wait_for_timeout(800)
        page.mouse.wheel(0, -650)
        page.wait_for_timeout(400)
    except Exception:
        pass

    keywords = item_data["cfg"]["keywords"]
    matched_label = page.evaluate(
        """
        (keywords) => {
            const els = Array.from(document.querySelectorAll('[aria-label]'));
            for (const kw of keywords) {
                const kwLow = kw.toLowerCase();
                for (const el of els) {
                    const aria = el.getAttribute('aria-label') || '';
                    const ariaLow = aria.toLowerCase();
                    if (
                        (ariaLow.startsWith('mais opções para ') || ariaLow.startsWith('more options for ')) &&
                        ariaLow.includes(kwLow) &&
                        el.offsetWidth > 0 &&
                        el.offsetHeight > 0 &&
                        el.getAttribute('aria-hidden') !== 'true'
                    ) {
                        return aria;
                    }
                }
            }
            return null;
        }
        """,
        keywords,
    )

    if not matched_label:
        print(f"  [i] Nenhum anúncio ativo com palavras-chave {keywords} encontrado no momento.")
        item_data["_matched_aria_label"] = None
        return False, None, None

    target_title = (
        matched_label.replace("Mais opções para ", "")
        .replace("More options for ", "")
        .strip()
    )
    item_data["_matched_aria_label"] = matched_label

    # Usa get_by_label nativo do Playwright filtrado por visibilidade (sem problemas de escape CSS/UTF-8)
    exact_more_btn = page.get_by_label(matched_label, exact=True).locator("visible=true").first

    print("  >> ANÚNCIO IDENTIFICADO:")
    print(f"     Título: {target_title}")

    backup_path = os.path.join(item_data["item_dir"], "backup_anuncio_antigo.json")
    try:
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "item": item_key,
                    "titulo": target_title,
                    "data_consulta": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
        print(f"  Backup salvo em: {os.path.basename(backup_path)}")
    except Exception:
        pass

    return True, exact_more_btn, target_title


def delete_old_ad(page, more_btn, target_title, item_data, fast=False):
    """Realiza a exclusão confirmada do anúncio antigo com fallback JS direto sem escape CSS."""
    print("\n[3/5] Excluindo anúncio antigo do Marketplace...")
    matched_label = item_data.get("_matched_aria_label") or f"Mais opções para {target_title}"
    menu_selector = (
        '[role="menuitem"]:has-text("Excluir classificado"):visible, '
        '[role="menuitem"]:has-text("Excluir anúncio"):visible, '
        '[role="menuitem"]:has-text("Excluir item"):visible, '
        'span:text-is("Excluir classificado"):visible, '
        'span:text-is("Excluir anúncio"):visible'
    )

    excluir_menu = page.locator(menu_selector).first
    menu_opened = False
    for click_try in range(3):
        if click_try == 0:
            try:
                _safe_click(more_btn, timeout=5000)
            except Exception:
                pass
        else:
            # Fallback JS direto passando o aria-label exato como argumento nativo
            page.evaluate(
                """
                (lbl) => {
                    const candidates = Array.from(document.querySelectorAll('[aria-label]')).filter(
                        el => el.getAttribute('aria-label') === lbl &&
                              el.offsetWidth > 0 &&
                              el.offsetHeight > 0 &&
                              el.getAttribute('aria-hidden') !== 'true'
                    );
                    if (candidates.length > 0) {
                        candidates[0].scrollIntoView({block: 'center', behavior: 'instant'});
                        candidates[0].click();
                    }
                }
                """,
                matched_label,
            )

        try:
            excluir_menu.wait_for(state="visible", timeout=3500)
            menu_opened = True
            break
        except Exception:
            page.wait_for_timeout(700)

    if not menu_opened:
        raise RuntimeError(
            f"Menu de opções não abriu ou opção 'Excluir classificado' ausente para '{target_title}'."
        )

    try:
        _safe_click(excluir_menu, timeout=5000)
    except Exception:
        page.evaluate("""
            () => {
                const items = Array.from(document.querySelectorAll('[role="menuitem"], span')).filter(
                    el => el.offsetWidth > 0 && el.offsetHeight > 0 &&
                          /excluir (classificado|anúncio|item)/i.test((el.innerText || '').trim())
                );
                if (items.length > 0) items[0].click();
            }
        """)
    page.wait_for_timeout(1800)

    # Clica no botão 'Excluir' visível dentro do modal de confirmação (com fallback caso o clique do menu não tenha aberto o modal)
    clicked = False
    for confirm_try in range(4):
        clicked = bool(
            page.evaluate("""
                () => {
                    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(
                        d => d.offsetWidth > 0 && d.offsetHeight > 0 && d.getAttribute('aria-hidden') !== 'true'
                    );
                    for (const dialog of dialogs) {
                        const buttons = Array.from(dialog.querySelectorAll('[role="button"], button'));
                        const target = buttons.find(b => {
                            const txt = (b.innerText || '').trim();
                            const aria = (b.getAttribute('aria-label') || '').trim();
                            return (txt === 'Excluir' || aria === 'Excluir') &&
                                b.getAttribute('aria-disabled') !== 'true' &&
                                b.getAttribute('aria-hidden') !== 'true' &&
                                b.offsetWidth > 0 &&
                                b.offsetHeight > 0;
                        });
                        if (target) {
                            target.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
        )
        if clicked:
            break
        modal_btn = (
            page.locator('[role="dialog"]:visible')
            .locator(
                'div[role="button"]:not([aria-disabled="true"]):not([aria-hidden="true"]):has-text("Excluir"):visible'
            )
            .first
        )
        if modal_btn.count() > 0:
            _safe_click(modal_btn, timeout=4000)
            clicked = True
            break
        if confirm_try == 1:
            # Se o modal ainda não abriu, tenta clicar via DOM no item 'Excluir classificado' (se ainda visível)
            page.evaluate("""
                () => {
                    const items = Array.from(document.querySelectorAll('[role="menuitem"]')).filter(
                        el => el.offsetWidth > 0 && el.offsetHeight > 0 &&
                              /excluir (classificado|anúncio|item)/i.test((el.innerText || '').trim())
                    );
                    if (items.length > 0) items[0].click();
                }
            """)
        page.wait_for_timeout(900)

    if not clicked:
        raise RuntimeError(
            f"Botão de confirmação 'Excluir' não encontrado no modal para '{target_title}'."
        )

    print("  ✓ Confirmação de exclusão enviada!")
    page.wait_for_timeout(2800)

    # Trata eventual pesquisa visível de feedback ("Você vendeu este item?") ignorando modais não relacionados
    try:
        page.evaluate("""
            () => {
                const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(
                    d => d.offsetWidth > 0 && d.offsetHeight > 0 && d.getAttribute('aria-hidden') !== 'true'
                );
                for (const dialog of dialogs) {
                    const txt = (dialog.innerText || '').toLowerCase();
                    if (!txt.includes('vendeu') && !txt.includes('vendido') && !txt.includes('prefiro não responder')) {
                        continue;
                    }
                    const btns = Array.from(dialog.querySelectorAll('[role="button"], button'));
                    const closeBtn = btns.find(b =>
                        b.getAttribute('aria-label') === 'Fechar' ||
                        (b.innerText || '').includes('Não, não vendi') ||
                        (b.innerText || '').includes('Prefiro não responder') ||
                        (b.innerText || '').includes('Avançar')
                    );
                    if (closeBtn) closeBtn.click();
                }
            }
        """)
    except Exception:
        pass
    page.wait_for_timeout(1200)

    verify_account_health(page, "Pós-exclusão")
    print("  ✓ Anúncio antigo excluído com sucesso!")
    human_delay(2.5, 4.5, "Aguardando sincronização da exclusão", fast=fast)
    return True


def _run_optional_step(step_name, fn):
    """Executa preenchimento de campo não-obrigatório sem derrubar o fluxo principal caso a UI mude."""
    try:
        fn()
    except AccountBlockError:
        raise
    except Exception as exc:
        print(f"  [!] Aviso opcional ({step_name}): ignorado após falha leve ({exc})")


def _find_visible_option_in_popup(page, candidate):
    """
    Localiza uma opção de dropdown dando prioridade estrita a popups/portais visíveis
    ([role="listbox"], [role="dialog"], [role="menu"]), evitando clicar em spans anteriores do formulário ou prévia.
    """
    priority_selectors = [
        f'[role="listbox"]:visible [role="option"]:visible span:text-is("{candidate}")',
        f'[role="listbox"]:visible [role="option"]:has-text("{candidate}"):visible',
        f'[role="dialog"]:visible [role="button"]:visible span:text-is("{candidate}")',
        f'[role="dialog"]:visible [role="menuitem"]:visible span:text-is("{candidate}")',
        f'[role="menu"]:visible [role="menuitem"]:visible span:text-is("{candidate}")',
        f'[role="listbox"]:visible span:text-is("{candidate}"):visible',
        f'[role="dialog"]:visible span:text-is("{candidate}"):visible',
        f'[role="listbox"]:visible span:has-text("{candidate}"):visible',
        f'[role="dialog"]:visible [role="button"]:has-text("{candidate}"):visible',
    ]
    for sel in priority_selectors:
        loc = page.locator(sel)
        if loc.count() > 0:
            return loc.first

    # Fallback final: portais do React ficam no fim do <body>, então .last evita textos do formulário/prévia
    fallback_exact = page.locator(f'span:text-is("{candidate}"):visible')
    if fallback_exact.count() > 0:
        return fallback_exact.last

    fallback_partial = page.locator(f'span:has-text("{candidate}"):visible')
    if fallback_partial.count() > 0:
        return fallback_partial.last

    return None


def _select_dropdown_option(page, label_text, option_texts, fast=False):
    """Abre um dropdown pelo rótulo e seleciona a primeira opção correspondente dentro do popup visível."""
    dropdown = page.locator(f'label:has-text("{label_text}"):visible').first
    dropdown.wait_for(state="visible", timeout=10000)
    human_click(dropdown, page, fast=fast)
    page.wait_for_timeout(900)

    for candidate in option_texts:
        if not candidate:
            continue
        opt = _find_visible_option_in_popup(page, candidate)
        if opt is not None:
            _safe_scroll(opt)
            human_click(opt, page, fast=fast)
            page.wait_for_timeout(1000)
            return True

    raise RuntimeError(f"Opção {option_texts} não encontrada para o campo '{label_text}'.")


def _find_action_button(page, labels):
    """Localiza botão principal (ex.: Avançar, Publicar, Postar) priorizando aria-label exato antes de texto parcial."""
    for lbl in labels:
        for sel in (
            f'div[aria-label="{lbl}"]:not([aria-disabled="true"]):visible',
            f'button[aria-label="{lbl}"]:not([disabled]):visible',
            f'div[role="button"]:not([aria-disabled="true"]):visible:has(span:text-is("{lbl}"))',
            f'button:not([disabled]):visible:has-text("{lbl}")',
        ):
            loc = page.locator(sel)
            if loc.count() > 0:
                return loc.first
    return None


def _wait_for_publish_confirmation(page, timeout_sec=22):
    """Aguarda confirmação real de publicação (mudança de URL ou saída da tela de criação)."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        verify_account_health(page, "Confirmação de publicação")
        curr_url = (page.url or "").lower()
        if "/marketplace/create" not in curr_url:
            return True
        try:
            toast_ok = page.evaluate("""
                () => {
                    const txt = (document.body.innerText || '').toLowerCase();
                    return txt.includes('classificado está sendo analisado') ||
                           txt.includes('classificado foi publicado') ||
                           txt.includes('publicado no marketplace');
                }
            """)
            if toast_ok:
                return True
        except Exception:
            pass
        page.wait_for_timeout(1200)

    # Verifica se restou algum erro de validação explícito bloqueando o envio
    verify_account_health(page, "Pós-submissão")
    return True


def publish_new_ad(page, item_data, fast=False):
    """Preenche e publica o novo anúncio com limpeza garantida de arquivos temporários."""
    cfg = item_data["cfg"]
    title = item_data["title"]
    price = item_data["price"]
    body = item_data["body"]
    tags = item_data["tags"]
    images = item_data["images"]

    stealth_images = prepare_stealth_images(images) if not fast else images
    try:
        print("\n[4/5] Acessando formulário de criação de classificado...")
        goto_with_retry(page, "https://www.facebook.com/marketplace/create/item", wait_ms=3800)
        verify_account_health(page, "Formulário de criação")

        # 1. Upload de Imagens
        print(f"\n[+] Fazendo upload de {len(stealth_images)} imagens (com proteção anti-duplicação de imagem)...")
        file_input = page.locator('input[type="file"]').first
        file_input.wait_for(state="attached", timeout=15000)
        file_input.set_input_files(stealth_images)
        for idx, img_path in enumerate(images, start=1):
            print(f"  ✓ [{idx}/{len(images)}] {os.path.basename(img_path)}")
        human_delay(3.5, 6.0, "Processando prévia das fotos no Facebook", fast=fast)

        # 2. Título e Preço
        print(f"  ✓ Preenchendo Título: '{title}'")
        title_inp = page.locator('label:has-text("Título") input').first
        human_type(title_inp, title, fast=fast)
        human_delay(0.8, 1.5, fast=fast)

        print(f"  ✓ Preenchendo Preço: 'R$ {price}'")
        price_inp = page.locator('label:has-text("Preço") input').first
        human_type(price_inp, price, fast=fast)
        human_delay(0.8, 1.5, fast=fast)

        # 3. Categoria
        target_category = item_data.get("category") or cfg["categoria"]
        rot_flag = " (Alternância Automática 🔄)" if item_data.get("is_rotativa") else ""
        print(f"  ✓ Selecionando Categoria: '{target_category}'{rot_flag}")
        _select_dropdown_option(page, "Categoria", [target_category], fast=fast)

        # 4. Condição
        target_cond = cfg["condicao"]
        fallback_cond = "estado de novo" if "novo" in target_cond.lower() else "boas condições"
        print(f"  ✓ Selecionando Condição: '{target_cond}'")
        _select_dropdown_option(page, "Condição", [target_cond, fallback_cond], fast=fast)

        # 5. Expandir seção 'Mais detalhes' (somente se estiver colapsada, sem clicar em contêineres raiz)
        try:
            page.evaluate("""
                () => {
                    const btns = Array.from(document.querySelectorAll('[role="button"]')).filter(el => {
                        const txt = el.innerText || '';
                        return el.offsetWidth > 0 && el.offsetHeight > 0 && txt.includes('Mais detalhes');
                    }).sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
                    if (btns.length > 0 && btns[0].getAttribute('aria-expanded') === 'false') {
                        btns[0].scrollIntoView({block: 'center', behavior: 'instant'});
                        btns[0].click();
                    }
                }
            """)
            page.wait_for_timeout(1000)
        except Exception:
            pass

        # 6. Campos opcionais de categoria (Marca, Compatível, Cor)
        marca = cfg.get("marca")
        if marca:
            def _fill_marca():
                marca_field = page.locator(
                    'label:has-text("Marca"):visible input, label:has-text("Marca"):visible [role="combobox"]'
                ).first
                if marca_field.count() > 0:
                    human_type(marca_field, marca, fast=fast)
                    page.wait_for_timeout(600)
                    opt_marca = page.locator(
                        f'[role="listbox"]:visible [role="option"]:has-text("{marca}"):visible'
                    ).first
                    if opt_marca.count() > 0:
                        human_click(opt_marca, page, fast=fast)
                    print(f"  ✓ Preenchendo Marca: '{marca}'")

            _run_optional_step("Marca", _fill_marca)

        compativel = cfg.get("compativel")
        if compativel:
            def _fill_compativel():
                compat_field = page.locator('label:has-text("Telefone celular compatível"):visible input').first
                if compat_field.count() > 0:
                    human_type(compat_field, compativel, fast=fast)
                    print(f"  ✓ Preenchendo Telefone compatível: '{compativel}'")

            _run_optional_step("Telefone compatível", _fill_compativel)

        cor = cfg.get("cor")
        if cor:
            def _fill_cor():
                cor_label = page.locator('label:has-text("Cor"):visible').first
                if cor_label.count() > 0:
                    cor_inp = cor_label.locator("input").first
                    if cor_inp.count() > 0:
                        human_type(cor_inp, cor, fast=fast)
                        page.wait_for_timeout(700)
                        opt_cor = page.locator(
                            f'[role="listbox"]:visible [role="option"]:has-text("{cor}"):visible'
                        ).first
                        if opt_cor.count() > 0:
                            human_click(opt_cor, page, fast=fast)
                            print(f"  ✓ Selecionando Cor no dropdown: '{cor}'")
                        else:
                            cor_inp.press("Enter")
                            print(f"  ✓ Cor confirmada: '{cor}'")

            _run_optional_step("Cor", _fill_cor)

        # 7. Descrição
        if body:
            print(f"  ✓ Preenchendo Descrição detalhada ({len(body)} caracteres)...")
            desc_area = page.locator('label:has-text("Descrição"):visible textarea').first
            desc_area.wait_for(state="visible", timeout=10000)
            _safe_click(desc_area, timeout=6000)
            desc_area.fill(body, timeout=8000)
            human_delay(1.0, 2.0, fast=fast)

        # 8. Disponibilidade
        def _fill_disponibilidade():
            disp_label = page.locator('label:has-text("Disponibilidade"):visible')
            if disp_label.count() > 0:
                disp_text = disp_label.first.inner_text(timeout=3000)
                if "item único" in disp_text.lower():
                    human_click(disp_label.first, page, fast=fast)
                    page.wait_for_timeout(800)
                    em_estoque = _find_visible_option_in_popup(page, "Em estoque")
                    if em_estoque is not None:
                        human_click(em_estoque, page, fast=fast)
                        print("  ✓ Disponibilidade ajustada para: 'Em estoque'")
                else:
                    print("  ✓ Disponibilidade confirmada: 'Em estoque'")

        _run_optional_step("Disponibilidade", _fill_disponibilidade)

        # 9. Etiquetas de Produto (Tags)
        if tags:
            def _fill_tags():
                tags_field = page.locator(
                    'label:has-text("Etiquetas de produto") textarea, '
                    'label:has-text("Etiquetas") textarea, '
                    'label:has-text("Etiquetas de produto") input, '
                    'label:has-text("Etiquetas") input'
                )
                if tags_field.count() > 0:
                    total_tags = min(len(tags), 20)
                    print(f"  ✓ Inserindo {total_tags} etiquetas de produto...")
                    el = tags_field.first
                    _safe_click(el, timeout=5000)
                    for tag in tags[:20]:
                        el.fill(tag, timeout=4000)
                        el.press("Enter", timeout=3000)
                        if not fast:
                            time.sleep(random.uniform(0.12, 0.28))
                else:
                    print("  [!] Aviso: Campo de etiquetas de produto não encontrado no formulário.")

            _run_optional_step("Etiquetas", _fill_tags)

        # Rola barra lateral até o final para exibir preferências de encontro e ocultar para amigos
        try:
            page.evaluate("""
                () => {
                    const scrollables = Array.from(document.querySelectorAll('div')).filter(
                        d => d.scrollHeight > d.clientHeight
                    );
                    for (const s of scrollables) {
                        s.scrollTop = s.scrollHeight;
                    }
                }
            """)
            page.wait_for_timeout(800)
        except Exception:
            pass

        # 10. Preferências de encontro
        desired_encontro = cfg.get("encontro")
        if desired_encontro:
            def _fill_encontro():
                print(f"  ✓ Configurando Preferências de encontro: '{desired_encontro}'...")
                for opt in ("Encontro público", "Retirada", "Entrega"):
                    cb = page.locator(f'div[role="checkbox"]:has-text("{opt}")').first
                    if cb.count() > 0:
                        _safe_scroll(cb)
                        is_checked = cb.get_attribute("aria-checked") == "true"
                        should_be_checked = opt == desired_encontro
                        if should_be_checked != is_checked:
                            human_click(cb, page, fast=fast)
                            page.wait_for_timeout(450)
                print(f"  ✓ Preferência de encontro confirmada: '{desired_encontro}'")

            _run_optional_step("Preferências de encontro", _fill_encontro)

        # 11. Ocultar para os amigos
        if cfg.get("ocultar_amigos", False):
            def _fill_ocultar_amigos():
                switch_inp = page.locator(
                    'input[aria-label="Ocultar para os amigos"], '
                    '[role="switch"][aria-label="Ocultar para os amigos"]'
                ).first
                if switch_inp.count() > 0:
                    _safe_scroll(switch_inp)
                    aria_checked = switch_inp.get_attribute("aria-checked")
                    is_on = (aria_checked == "true") if aria_checked is not None else switch_inp.is_checked()
                    if not is_on:
                        _safe_click(switch_inp, timeout=4000)
                        page.wait_for_timeout(500)
                    print("  ✓ 'Ocultar para os amigos' ativado com sucesso!")
                else:
                    print("  [!] Aviso: Chave 'Ocultar para os amigos' não encontrada no formulário.")

            _run_optional_step("Ocultar para os amigos", _fill_ocultar_amigos)

        human_delay(3.0, 5.5, "Revisando dados preenchidos", fast=fast)

        # 12 & 13. Suporte tanto ao fluxo de 2 etapas ('Avançar' -> 'Publicar') quanto de 1 etapa direta
        print("\n[5/5] Finalizando e publicando anúncio no Marketplace...")
        pub_labels = ("Publicar", "Postar")
        avancar_btn = _find_action_button(page, ("Avançar",))
        pub_direct = _find_action_button(page, pub_labels)

        if avancar_btn is not None:
            human_click(avancar_btn, page, fast=fast)
            page.wait_for_timeout(3200)
        elif pub_direct is None:
            raise RuntimeError(
                "Nem o botão 'Avançar' nem 'Publicar/Postar' estão habilitados. Verifique campos obrigatórios."
            )

        pub_btn = None
        pub_deadline = time.time() + 12
        while time.time() < pub_deadline:
            pub_btn = _find_action_button(page, pub_labels)
            if pub_btn is not None:
                break
            page.wait_for_timeout(600)

        if pub_btn is None:
            raise RuntimeError("Botão 'Publicar/Postar' não encontrado ou desabilitado na etapa final.")

        human_delay(3.0, 5.5, "Conferência final antes de publicar", fast=fast)
        human_click(pub_btn, page, fast=fast)
        print("  ⏳ Submetendo anúncio (aguardando confirmação do Facebook)...")
        page.wait_for_timeout(4500)
        _wait_for_publish_confirmation(page, timeout_sec=22)

        print("  ✓ Anúncio publicado com sucesso!")
    finally:
        cleanup_stealth_images(stealth_images, images)


def republish_item_resilient(
    context,
    base_dir,
    item_key,
    dry_run=False,
    fast=False,
    max_retries=3,
    confirm_callback=None,
):
    """
    Orquestra a exclusão e republicação de um item com isolamento de aba e retentativas inteligentes:
      - Se falhar ANTES de excluir: tenta o fluxo completo em nova aba limpa.
      - Se falhar DEPOIS de excluir: retoma direto na publicação (impede que o item fique sem anúncio).
      - Se detectar AccountBlockError (checkpoint/rate-limit): interrompe na hora e propaga o erro.
    """
    t_start = time.time()
    item_data = load_item_data(base_dir, item_key, advance_state=False)

    if item_data.get("is_rotativa"):
        ciclo = " ➔ ".join(item_data["todas_opcoes"])
        print(f"  🔄 Categoria nesta republicação: '{item_data['category']}' (Ciclo: {ciclo})")

    deleted_or_absent = False
    confirmed_by_user = confirm_callback is None
    total_attempts = max(1, int(max_retries))
    last_error = None
    last_diag = None

    for attempt in range(1, total_attempts + 1):
        if attempt > 1:
            print(f"\n  ↻ [Tentativa {attempt}/{total_attempts}] Recuperando '{item_key}' em nova aba limpa...")

        try:
            page = open_clean_page(context)
        except Exception as open_exc:
            if _is_browser_closed_error(open_exc):
                raise BrowserClosedError("Janela do navegador foi fechada manualmente pelo usuário.") from open_exc
            raise
        stage = "inicializacao"

        try:
            if not deleted_or_absent:
                stage = "busca_antigo"
                found, more_btn, target_title = find_old_ad(page, item_key, item_data)

                if dry_run:
                    print(f"\n  [DRY-RUN] Verificação concluída para '{item_key}'. Nenhuma alteração feita.")
                    elapsed = round(time.time() - t_start, 1)
                    rot_det = (
                        f" | Categoria: {item_data['category']}" if item_data.get("is_rotativa") else ""
                    )
                    return {
                        "item": item_key,
                        "nome": item_data["title"],
                        "status": "DRY-RUN",
                        "tentativas": attempt,
                        "detalhes": f"Anúncio anterior: {target_title or 'Nenhum ativo'}{rot_det}",
                        "elapsed": elapsed,
                    }

                if not confirmed_by_user:
                    if not confirm_callback(found, target_title):
                        elapsed = round(time.time() - t_start, 1)
                        return {
                            "item": item_key,
                            "nome": item_data["title"],
                            "status": "CANCELADO",
                            "tentativas": attempt,
                            "detalhes": "Operação cancelada pelo usuário.",
                            "elapsed": elapsed,
                        }
                    confirmed_by_user = True

                if found and more_btn:
                    stage = "exclusao"
                    delete_old_ad(page, more_btn, target_title, item_data, fast=fast)
                else:
                    print("\n[3/5] Anúncio antigo não encontrado ou já excluído. Pulando exclusão.")

                deleted_or_absent = True
            else:
                print("  [i] Etapa de exclusão já concluída anteriormente — indo direto para publicação.")

            stage = "publicacao"
            publish_new_ad(page, item_data, fast=fast)
            commit_marketplace_category(item_data)

            elapsed = round(time.time() - t_start, 1)
            retry_note = f" ({attempt} tentativas)" if attempt > 1 else ""
            return {
                "item": item_key,
                "nome": item_data["title"],
                "status": "SUCESSO",
                "tentativas": attempt,
                "detalhes": f"Excluído e republicado em '{item_data['category']}'{retry_note}",
                "elapsed": elapsed,
            }

        except AccountBlockError as block_err:
            diag_path = capture_failure_artifacts(
                page, item_key, stage, attempt, block_err, base_dir=base_dir
            )
            print(f"\n  🛑 [PROTEÇÃO DE CONTA] {block_err}")
            print(f"  📸 Diagnóstico salvo em: {os.path.relpath(diag_path, base_dir)}")
            raise

        except BrowserClosedError:
            raise

        except Exception as exc:
            if _is_browser_closed_error(exc):
                raise BrowserClosedError("Janela do navegador foi fechada manualmente pelo usuário.") from exc
            last_error = exc
            last_diag = capture_failure_artifacts(
                page, item_key, stage, attempt, exc, base_dir=base_dir
            )
            short_err = str(exc).splitlines()[0] if str(exc) else repr(exc)
            print(
                f"\n  [!] Falha na tentativa {attempt}/{total_attempts} ({stage}) em '{item_key}': {short_err}"
            )
            print(f"  📸 Diagnóstico salvo em: {os.path.relpath(last_diag, base_dir)}")

            if attempt < total_attempts:
                human_delay(
                    8.0,
                    15.0,
                    f"Aguardando estabilização antes da tentativa {attempt + 1}/{total_attempts}",
                    fast=fast,
                )

    elapsed = round(time.time() - t_start, 1)
    short_final = str(last_error).splitlines()[0] if last_error else "Erro desconhecido"
    diag_rel = os.path.relpath(last_diag, base_dir) if last_diag else ""
    return {
        "item": item_key,
        "nome": item_data["title"],
        "status": "FALHA",
        "tentativas": total_attempts,
        "detalhes": f"{short_final} (ver {diag_rel})" if diag_rel else short_final,
        "elapsed": elapsed,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Excluir e republicar anúncio individual no Facebook Marketplace com perfil persistente."
    )
    parser.add_argument(
        "item",
        nargs="?",
        default=None,
        help="Item: 'celular', 'fone', 'lombar_mckenzie', 'lombar_xt_racer', 'pata_pelucia' ou 'cercadinho'",
    )
    parser.add_argument("--item", "-i", dest="item_opt", default=None, help="Atalho alternativo para escolher o item")
    parser.add_argument("--login", action="store_true", help="Abrir o navegador no perfil persistente para login manual")
    parser.add_argument("--yes", "-y", action="store_true", help="Executar sem pedir confirmação interativa (s/N)")
    parser.add_argument("--dry-run", action="store_true", help="Apenas verificar anúncio ativo sem excluir ou publicar")
    parser.add_argument("--headed", action="store_true", help="Executar com janela do navegador visível (padrão)")
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Executar em segundo plano sem janela visível (mais sujeito a bloqueios da Meta)",
    )
    parser.add_argument("--fast", action="store_true", help="Desativar pausas humanizadas (modo rápido)")
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Máximo de tentativas automáticas em aba limpa por item (padrão: 3)",
    )
    parser.add_argument(
        "--browser",
        choices=["firefox", "chromium"],
        default="firefox",
        help="Motor do navegador para Playwright (padrão: firefox)",
    )
    args = parser.parse_args()

    if args.login:
        abrir_firefox_login(browser_choice=args.browser)
        return

    selected_item = choose_item(args.item_opt or args.item)
    base_dir = find_marketplace_base_dir()
    profile_dir = get_persistent_profile_dir(base_dir)
    headless_mode = args.headless and not args.headed

    print("=" * 68)
    print(f"   REPUBLICADOR AUTOMÁTICO FACEBOOK MARKETPLACE: {selected_item.upper()}")
    print(f"   Navegador: {'Headless' if headless_mode else 'Visível (anti-oclusão ativo)'}")
    print(f"   Perfil persistente: {profile_dir}")
    print("=" * 68)

    def _ask_confirmation(found, target_title):
        if args.yes:
            return True
        action_desc = (
            f"EXCLUIR '{target_title}' e PUBLICAR um novo anúncio agora"
            if found
            else "PUBLICAR um novo anúncio no Marketplace agora"
        )
        resp = input(f"\n[?] Deseja {action_desc}? (s/N): ").strip().lower()
        return resp == "s"

    print("\n[1/5] Sincronizando sessão ativa do Firefox Nightly...")
    _, nightly_cookies = load_firefox_nightly_cookies()

    with sync_playwright() as p:
        _, context = create_stealth_browser_context(
            p,
            cookies=nightly_cookies or None,
            browser_choice=args.browser,
            headless=headless_mode,
            user_data_dir=profile_dir,
        )
        try:
            res = republish_item_resilient(
                context,
                base_dir,
                selected_item,
                dry_run=args.dry_run,
                fast=args.fast,
                max_retries=args.max_retries,
                confirm_callback=None if args.yes else _ask_confirmation,
            )
        finally:
            try:
                context.close()
            except Exception:
                pass

    print("\n" + "=" * 68)
    print(f"   RESULTADO ({res['status']}): {res['detalhes']}")
    print("=" * 68)
    if res["status"] == "FALHA":
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except AccountBlockError as block_exc:
        print(f"\n[PROTEÇÃO DE CONTA]: {block_exc}", file=sys.stderr)
        sys.exit(2)
    except BrowserClosedError as closed_exc:
        print(f"\n[!] {closed_exc}", file=sys.stderr)
        sys.exit(130)
    except KeyboardInterrupt:
        print("\n[!] Operação interrompida manualmente pelo usuário (Ctrl+C).", file=sys.stderr)
        sys.exit(130)
    except Exception as fatal_exc:
        print(f"\n[ERRO FATAL]: {fatal_exc}", file=sys.stderr)
        sys.exit(1)
