#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes unitários de robustez para republicar_marketplace e republicar_tudo (padrão AAA)."""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import republicar_marketplace as rm


class FakePage:
    def __init__(self, url="https://www.facebook.com/marketplace/you/selling", alert_text=""):
        self.url = url
        self._alert_text = alert_text
        self._closed = False
        self.closed_without_beforeunload = False

    def is_closed(self):
        return self._closed

    def title(self):
        return "Facebook Marketplace"

    def set_default_timeout(self, ms):
        pass

    def set_default_navigation_timeout(self, ms):
        pass

    def on(self, event, handler):
        pass

    def close(self, run_before_unload=True):
        self._closed = True
        self.closed_without_beforeunload = not run_before_unload

    def locator(self, selector):
        loc = MagicMock()
        loc.count.return_value = 0
        return loc

    def evaluate(self, script):
        return self._alert_text

    def screenshot(self, path, **kwargs):
        with open(path, "wb") as f:
            f.write(b"PNG_STUB")


class FakeContext:
    def __init__(self):
        self.pages = []
        self.created_pages = []

    def new_page(self):
        p = FakePage()
        self.pages.append(p)
        self.created_pages.append(p)
        return p


class TestMarketplaceRobustness(unittest.TestCase):
    def test_firefox_anti_occlusion_prefs_enabled(self):
        # Arrange
        pw = MagicMock()
        fake_ctx = MagicMock()
        pw.firefox.launch_persistent_context.return_value = fake_ctx

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Act
            _, ctx = rm.create_stealth_browser_context(
                pw, browser_choice="firefox", headless=False, user_data_dir=tmp_dir
            )

            # Assert
            self.assertIs(ctx, fake_ctx)
            call_kwargs = pw.firefox.launch_persistent_context.call_args.kwargs
            prefs = call_kwargs["firefox_user_prefs"]
            self.assertFalse(prefs["widget.windows.window_occlusion_tracking.enabled"])
            self.assertFalse(prefs["dom.timeout.enable_budget_timer_throttling"])
            self.assertFalse(prefs["dom.ipc.processPriorityManager.backgroundUsesEcoQoS"])
            self.assertFalse(prefs["browser.zoom.siteSpecific"])
            self.assertEqual(prefs["zoom.minPercent"], 100)
            self.assertEqual(prefs["zoom.maxPercent"], 100)
            self.assertEqual(call_kwargs["viewport"], {"width": 1240, "height": 620})
            fake_ctx.set_default_timeout.assert_called_once_with(rm.DEFAULT_ACTION_TIMEOUT_MS)

    def test_verify_account_health_raises_on_checkpoint_url(self):
        # Arrange
        page = FakePage(url="https://www.facebook.com/checkpoint/1501092823525282/")

        # Act & Assert
        with self.assertRaises(rm.AccountBlockError):
            rm.verify_account_health(page, "Teste Checkpoint")

    def test_verify_account_health_raises_on_rate_limit_dialog(self):
        # Arrange
        page = FakePage(
            url="https://www.facebook.com/marketplace/create/item",
            alert_text="aviso: você está fazendo isso rápido demais. tente mais tarde.",
        )

        # Act & Assert
        with self.assertRaises(rm.AccountBlockError):
            rm.verify_account_health(page, "Teste Rate Limit")

    def test_open_clean_page_closes_dirty_tabs_without_beforeunload(self):
        # Arrange
        ctx = FakeContext()
        dirty_tab = ctx.new_page()

        # Act
        clean_tab = rm.open_clean_page(ctx)

        # Assert
        self.assertIsNot(clean_tab, dirty_tab)
        self.assertTrue(dirty_tab.is_closed())
        self.assertTrue(dirty_tab.closed_without_beforeunload)
        self.assertFalse(clean_tab.is_closed())

    def test_safe_click_falls_back_to_js_without_force_click(self):
        # Arrange
        loc = MagicMock()
        loc.click.side_effect = TimeoutError("normal timeout")

        # Act
        rm._safe_click(loc, timeout=100)

        # Assert: nunca usa force=True (que clica em overlays/coordenadas erradas), vai direto para DOM .click()
        self.assertEqual(loc.click.call_count, 1)
        self.assertNotIn("force", loc.click.call_args.kwargs)
        loc.evaluate.assert_any_call("el => { el.focus(); el.click(); }")

    def test_republish_resumes_only_publish_after_delete_succeeds(self):
        # Arrange: Cenário de retomada (exclui na t1, falha no título, recupera na t2 sem re-excluir)
        with tempfile.TemporaryDirectory() as tmp_base:
            fone_dir = os.path.join(tmp_base, "fone")
            os.makedirs(fone_dir, exist_ok=True)
            with open(os.path.join(fone_dir, "fone1.jpg"), "wb") as f:
                f.write(b"JPG")

            ctx = FakeContext()
            publish_calls = {"count": 0}

            def flaky_publish(page, item_data, fast=False):
                publish_calls["count"] += 1
                if publish_calls["count"] == 1:
                    raise TimeoutError("Locator.click: Timeout exceeded on Título")

            with patch.object(rm, "find_old_ad", return_value=(True, MagicMock(), "Headset Antigo")) as m_find, \
                 patch.object(rm, "delete_old_ad", return_value=True) as m_del, \
                 patch.object(rm, "publish_new_ad", side_effect=flaky_publish) as m_pub:
                # Act
                res = rm.republish_item_resilient(
                    ctx, tmp_base, "fone", dry_run=False, fast=True, max_retries=3
                )

                # Assert
                self.assertEqual(res["status"], "SUCESSO")
                self.assertEqual(res["tentativas"], 2)
                self.assertEqual(m_find.call_count, 1)
                self.assertEqual(m_del.call_count, 1)
                self.assertEqual(m_pub.call_count, 2)
                self.assertEqual(len(ctx.created_pages), 2)
                self.assertTrue(os.path.isdir(os.path.join(tmp_base, "logs")))

    def test_republish_aborts_immediately_on_account_block_without_retry(self):
        # Arrange
        with tempfile.TemporaryDirectory() as tmp_base:
            cel_dir = os.path.join(tmp_base, "celular")
            os.makedirs(cel_dir, exist_ok=True)
            with open(os.path.join(cel_dir, "cel1.jpg"), "wb") as f:
                f.write(b"JPG")

            ctx = FakeContext()
            with patch.object(
                rm, "find_old_ad", side_effect=rm.AccountBlockError("Checkpoint detectado")
            ) as m_find:
                # Act & Assert
                with self.assertRaises(rm.AccountBlockError):
                    rm.republish_item_resilient(
                        ctx, tmp_base, "celular", dry_run=False, fast=True, max_retries=3
                    )
                self.assertEqual(m_find.call_count, 1)

    def test_category_rotation_only_commits_after_publish_success(self):
        # Arrange
        with tempfile.TemporaryDirectory() as tmp_base:
            mck_dir = os.path.join(tmp_base, "lombar_mckenzie")
            os.makedirs(mck_dir, exist_ok=True)
            with open(os.path.join(mck_dir, "img1.jpg"), "wb") as f:
                f.write(b"JPG")
            state_file = os.path.join(mck_dir, "categoria_rotativa.json")

            # Act 1: load sem advance_state não deve gravar arquivo antes de publicar
            item_data = rm.load_item_data(tmp_base, "lombar_mckenzie", advance_state=False)
            self.assertFalse(os.path.exists(state_file))

            # Act 2: commit após publicação grava a categoria escolhida
            rm.commit_marketplace_category(item_data)
            self.assertTrue(os.path.exists(state_file))
            with open(state_file, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["ultima_categoria"], item_data["category"])

    def test_browser_closed_by_user_aborts_immediately_without_retries(self):
        # Arrange
        with tempfile.TemporaryDirectory() as tmp_base:
            cel_dir = os.path.join(tmp_base, "celular")
            os.makedirs(cel_dir, exist_ok=True)
            with open(os.path.join(cel_dir, "cel1.jpg"), "wb") as f:
                f.write(b"JPG")

            ctx = FakeContext()
            with patch.object(
                rm,
                "find_old_ad",
                side_effect=RuntimeError("Target page, context or browser has been closed"),
            ) as m_find:
                # Act & Assert
                with self.assertRaises(rm.BrowserClosedError):
                    rm.republish_item_resilient(
                        ctx, tmp_base, "celular", dry_run=False, fast=True, max_retries=3
                    )
                self.assertEqual(m_find.call_count, 1)

    def test_real_firefox_delete_old_ad_with_portuguese_accents_and_hidden_dialogs(self):
        # Arrange: reproduz em Firefox real o DOM exato do Facebook ('Mais opções para ...', gaveta oculta e botão duplicado oculto)
        html = """<!DOCTYPE html>
        <html lang="pt-BR"><head><meta charset="utf-8"></head><body>
          <!-- Gaveta oculta de Notificações (idêntica à do Facebook) -->
          <div role="dialog" style="display:none">Notificações Tudo Não lidas</div>

          <!-- Botão responsivo oculto duplicado -->
          <div role="button" aria-label="Mais opções para Suporte Lombar XT Racer Original Cinza – Pouco Uso" style="display:none">...</div>

          <!-- Botão visível real do card -->
          <div id="realMoreBtn" role="button" tabindex="0"
               aria-label="Mais opções para Suporte Lombar XT Racer Original Cinza – Pouco Uso"
               style="width:40px;height:36px;background:#333;color:#fff;cursor:pointer"
               onclick="document.getElementById('menu').style.display='block'">...</div>

          <!-- Menu suspenso -->
          <div id="menu" style="display:none">
            <div role="menuitem" style="width:180px;height:32px;cursor:pointer"
                 onclick="document.getElementById('confirmModal').style.display='block'">
              <span>Excluir classificado</span>
            </div>
          </div>

          <!-- Modal visível de confirmação -->
          <div id="confirmModal" role="dialog" style="display:none;width:320px;height:160px">
            <div role="button" aria-label="Excluir" style="width:100px;height:36px;cursor:pointer"
                 onclick="window.__deletedConfirmed = true; this.parentElement.style.display='none'">Excluir</div>
          </div>
        </body></html>"""

        with rm.sync_playwright() as p:
            browser = p.firefox.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)

                with patch.object(rm, "goto_with_retry", return_value=None):
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        item_data = {
                            "cfg": rm.ITENS_CONFIG["lombar_xt_racer"],
                            "item_dir": tmp_dir,
                        }
                        # Act
                        found, more_btn, title = rm.find_old_ad(page, "lombar_xt_racer", item_data)
                        self.assertTrue(found)
                        self.assertEqual(title, "Suporte Lombar XT Racer Original Cinza – Pouco Uso")

                        deleted = rm.delete_old_ad(page, more_btn, title, item_data, fast=True)

                        # Assert
                        self.assertTrue(deleted)
                        self.assertTrue(page.evaluate("() => window.__deletedConfirmed === true"))
            finally:
                browser.close()

    def test_extract_facebook_cookies_filters_expired_and_partitioned_and_preserves_flags(self):
        # Arrange
        future_ms = (int(time.time()) + 86400) * 1000
        past_ms = (int(time.time()) - 3600) * 1000

        with tempfile.TemporaryDirectory() as tmp_profile:
            db_path = os.path.join(tmp_profile, "cookies.sqlite")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE moz_cookies (
                    host TEXT, name TEXT, value TEXT, path TEXT,
                    isSecure INTEGER, isHttpOnly INTEGER, sameSite INTEGER,
                    expiry INTEGER, originAttributes TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (".facebook.com", "c_user", "12345", "/", 1, 0, 0, future_ms, ""),
                    (".facebook.com", "xs", "secret_xs", "/", 1, 1, 0, future_ms, ""),
                    (".facebook.com", "ps_l", "1", "/", 1, 1, 1, future_ms, ""),
                    (".facebook.com", "expired_tok", "old", "/", 1, 1, 0, past_ms, ""),
                    (".facebook.com", "c_user", "wrong_partition", "/", 1, 0, 0, future_ms, "^partitionKey=(https,other.com)"),
                ],
            )
            conn.commit()
            conn.close()

            # Act
            cookies = rm.extract_facebook_cookies(tmp_profile)

            # Assert
            by_name = {c["name"]: c for c in cookies}
            self.assertEqual(set(by_name.keys()), {"c_user", "xs", "ps_l"})
            self.assertEqual(by_name["c_user"]["value"], "12345")
            self.assertFalse(by_name["c_user"]["httpOnly"])
            self.assertEqual(by_name["c_user"]["sameSite"], "None")
            self.assertTrue(by_name["xs"]["httpOnly"])
            self.assertEqual(by_name["ps_l"]["sameSite"], "Lax")
            self.assertEqual(by_name["xs"]["expires"], future_ms // 1000)

    def test_load_firefox_nightly_cookies_skips_logged_out_profile(self):
        # Arrange
        future_sec = int(time.time()) + 86400
        logged_out = [{"name": "datr", "value": "abc", "domain": ".facebook.com", "path": "/", "expires": future_sec}]
        logged_in = logged_out + [
            {"name": "c_user", "value": "123", "domain": ".facebook.com", "path": "/", "expires": future_sec},
            {"name": "xs", "value": "xyz", "domain": ".facebook.com", "path": "/", "expires": future_sec},
        ]

        with patch.object(rm, "find_firefox_profile", return_value="C:/fake/y1cw0jj6.default-nightly"):
            with patch.object(rm, "extract_facebook_cookies", return_value=logged_out):
                _, res_out = rm.load_firefox_nightly_cookies()
                self.assertEqual(res_out, [])

            with patch.object(rm, "extract_facebook_cookies", return_value=logged_in):
                _, res_in = rm.load_firefox_nightly_cookies()
                self.assertEqual(len(res_in), 3)

    def test_create_stealth_browser_context_clears_stale_fb_cookies_and_injects_nightly_session(self):
        # Arrange
        pw = MagicMock()
        fake_ctx = MagicMock()
        pw.firefox.launch_persistent_context.return_value = fake_ctx
        future_sec = int(time.time()) + 86400
        nightly_cookies = [
            {"name": "c_user", "value": "123", "domain": ".facebook.com", "path": "/", "expires": future_sec},
            {"name": "xs", "value": "xyz", "domain": ".facebook.com", "path": "/", "expires": future_sec},
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Act
            rm.create_stealth_browser_context(
                pw, cookies=nightly_cookies, browser_choice="firefox", headless=True, user_data_dir=tmp_dir
            )

            # Assert
            fake_ctx.clear_cookies.assert_called_once()
            fake_ctx.add_cookies.assert_called_once_with(nightly_cookies)

    def test_ventilador_removed_from_marketplace_options(self):
        # Arrange
        import republicar_tudo as rt

        # Act & Assert
        self.assertNotIn("ventilador", rm.ITENS_CONFIG)
        self.assertNotIn("ventilador", rt.ITENS_PADRAO)
        self.assertIn("pata_pelucia", rm.ITENS_CONFIG)
        self.assertIn("pata_pelucia", rt.ITENS_PADRAO)
        self.assertEqual(rm.choose_item("1"), "celular")
        self.assertEqual(rm.choose_item("2"), "fone")
        self.assertEqual(rm.choose_item("3"), "lombar_mckenzie")
        self.assertEqual(rm.choose_item("4"), "lombar_xt_racer")
        self.assertEqual(rm.choose_item("5"), "pata_pelucia")
        self.assertEqual(rm.choose_item("pata"), "pata_pelucia")
        self.assertEqual(rm.choose_item("6"), "cercadinho")

    def test_reset_firefox_profile_zoom_removes_saved_site_zoom(self):
        # Arrange
        with tempfile.TemporaryDirectory() as tmp_profile:
            db_path = os.path.join(tmp_profile, "content-prefs.sqlite")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE groups (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("CREATE TABLE prefs (id INTEGER PRIMARY KEY, groupID INTEGER, settingID INTEGER, value ANY)")
            conn.execute("INSERT INTO groups VALUES (1, 'www.facebook.com')")
            conn.execute("INSERT INTO settings VALUES (1, 'browser.content.full-zoom'), (2, 'other.setting')")
            conn.execute("INSERT INTO prefs VALUES (1, 1, 1, 0.7), (2, 1, 2, 'keep')")
            conn.commit()
            conn.close()

            # Act
            rm._reset_firefox_profile_zoom(tmp_profile)

            # Assert
            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT settingID, value FROM prefs").fetchall()
            conn.close()
            self.assertEqual(rows, [(2, "keep")])

    def test_popup_option_and_action_button_ignore_earlier_page_text_in_real_firefox(self):
        # Arrange: reproduz texto duplicado na prévia do anúncio antes do portal do dropdown/botão final
        html = """<!DOCTYPE html>
        <html lang="pt-BR"><head><meta charset="utf-8"></head><body>
          <div id="preview">
            <span>Telefones celulares</span>
            <div role="button" onclick="window.__clicked='wrong_pub'"><span>Publicar em mais lugares</span></div>
          </div>
          <div role="listbox">
            <div role="option" onclick="window.__clicked='right_opt'"><span>Telefones celulares</span></div>
          </div>
          <div role="button" aria-label="Publicar" onclick="window.__clicked='right_pub'"><span>Publicar</span></div>
        </body></html>"""

        with rm.sync_playwright() as p:
            browser = p.firefox.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)

                # Act & Assert 1: opção de dropdown deve acertar o [role="option"], não o span da prévia
                opt = rm._find_visible_option_in_popup(page, "Telefones celulares")
                self.assertIsNotNone(opt)
                opt.click()
                self.assertEqual(page.evaluate("() => window.__clicked"), "right_opt")

                # Act & Assert 2: botão de ação deve acertar aria-label="Publicar", não "Publicar em mais lugares"
                pub_btn = rm._find_action_button(page, ("Publicar", "Postar"))
                self.assertIsNotNone(pub_btn)
                pub_btn.click()
                self.assertEqual(page.evaluate("() => window.__clicked"), "right_pub")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
