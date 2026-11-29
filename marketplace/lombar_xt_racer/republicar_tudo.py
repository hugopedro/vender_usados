#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Script resiliente de republicação em lote para o Facebook Marketplace.
Executa sequencialmente a exclusão e nova publicação dos itens ativos:
  1) Celular (Samsung Galaxy S23)
  2) Fone (Headset JBL Quantum 400)
  3) Suporte Lombar McKenzie Original
  4) Suporte Lombar XT Racer Original Cinza
  5) Pata de Pelúcia (Patinha Gordinha e Fofa)

Recursos de robustez:
  - Perfil persistente (.fb_profile) com proteção anti-oclusão no Windows
  - Isolamento total por aba limpa em cada item e tentativa
  - Retentativa inteligente (até 3x por padrão) apenas da etapa pendente
  - Parada imediata do lote ao detectar checkpoint, sessão expirada ou rate-limit
  - Logs e screenshots automáticos em logs/ para qualquer falha
"""

import argparse
import json
import os
import sys
import time
import warnings

current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

warnings.filterwarnings("ignore")

from playwright.sync_api import sync_playwright

from republicar_marketplace import (
    ITENS_CONFIG,
    AccountBlockError,
    BrowserClosedError,
    abrir_firefox_login,
    capture_failure_artifacts,
    create_stealth_browser_context,
    find_marketplace_base_dir,
    get_logs_dir,
    get_persistent_profile_dir,
    goto_with_retry,
    human_delay,
    load_firefox_nightly_cookies,
    open_clean_page,
    republish_item_resilient,
    verify_account_health,
)

ITENS_PADRAO = ["celular", "fone", "lombar_mckenzie", "lombar_xt_racer", "pata_pelucia"]


def processar_item(context_or_page, base_dir, item_key, dry_run=False, fast=False, max_retries=3):
    """Executa a rotina resiliente de exclusão e republicação para um item individual."""
    ctx = getattr(context_or_page, "context", context_or_page)
    return republish_item_resilient(
        ctx,
        base_dir,
        item_key,
        dry_run=dry_run,
        fast=fast,
        max_retries=max_retries,
    )


def _save_batch_report(base_dir, resultados, total_elapsed, aborted_by_block=False):
    """Salva resumo JSON da última execução em lote em logs/ultimo_relatorio.json."""
    logs_dir = get_logs_dir(base_dir)
    report_path = os.path.join(logs_dir, "ultimo_relatorio.json")
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "executado_em": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "tempo_total_s": total_elapsed,
                    "interrompido_por_protecao_conta": aborted_by_block,
                    "resultados": resultados,
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(
        description="Republicar automaticamente todos os itens ativos no Facebook Marketplace com recuperação de falhas."
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Abrir o navegador no perfil persistente para autenticar manualmente no Facebook.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Apenas verifica a identificação dos anúncios sem excluir ou publicar nada.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Executar com a janela do navegador visível (padrão).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Executar em segundo plano sem janela visível (mais sujeito a bloqueios da Meta).",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Desativar pausas humanizadas (modo rápido).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Número máximo de tentativas por item em aba limpa (padrão: 3).",
    )
    parser.add_argument(
        "--delay-min",
        type=float,
        default=10.0,
        help="Tempo mínimo de espera (segundos) entre anúncios (padrão: 10.0s).",
    )
    parser.add_argument(
        "--delay-max",
        type=float,
        default=15.0,
        help="Tempo máximo de espera (segundos) entre anúncios (padrão: 15.0s).",
    )
    parser.add_argument(
        "--browser",
        choices=["firefox", "chromium"],
        default="firefox",
        help="Motor do navegador para Playwright (padrão: firefox).",
    )
    parser.add_argument(
        "--itens",
        nargs="+",
        default=ITENS_PADRAO,
        help=f"Lista de itens a processar (padrão: {' '.join(ITENS_PADRAO)}).",
    )
    args = parser.parse_args()

    if args.login:
        abrir_firefox_login(browser_choice=args.browser)
        return

    itens_validos = []
    for it in args.itens:
        it_clean = it.strip().lower()
        if it_clean in ITENS_CONFIG:
            itens_validos.append(it_clean)
        else:
            print(f"[!] Aviso: Item '{it}' não reconhecido. Opções válidas: {list(ITENS_CONFIG.keys())}")

    if not itens_validos:
        print("[ERRO]: Nenhum item válido selecionado para republicação.", file=sys.stderr)
        sys.exit(1)

    if args.delay_max < args.delay_min:
        args.delay_max = args.delay_min

    base_dir = find_marketplace_base_dir()
    profile_dir = get_persistent_profile_dir(base_dir)
    headless_mode = args.headless and not args.headed

    print("=" * 72)
    print("      REPUBLICADOR TOTAL AUTOMÁTICO - FACEBOOK MARKETPLACE")
    print("=" * 72)
    print(f"Modo: {'DRY-RUN (Simulação)' if args.dry_run else 'EXECUÇÃO REAL (Resiliente)'}")
    print(f"Itens na fila ({len(itens_validos)}): {', '.join(i.upper() for i in itens_validos)}")
    print(f"Tentativas por item: até {max(1, args.max_retries)}x (retomada inteligente)")
    print(f"Cooldown entre itens: {args.delay_min}s a {args.delay_max}s")
    print(f"Navegador: {'Segundo plano (Headless)' if headless_mode else 'Visível (anti-oclusão ativo)'}")
    print(f"Perfil persistente: {profile_dir}")
    print("=" * 72)

    resultados = []
    aborted_by_block = False
    t_global_start = time.time()

    print("\n[Sessão] Sincronizando cookies do Facebook a partir do Firefox Nightly...")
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
            # Validação antecipada da sessão e integridade da conta
            print("\n[Verificação] Checando status da sessão e saúde da conta no Facebook...")
            check_page = open_clean_page(context)
            try:
                goto_with_retry(check_page, "https://www.facebook.com/marketplace/you/selling", wait_ms=3500)
                verify_account_health(check_page, "Verificação inicial")
            except AccountBlockError as init_block:
                diag = capture_failure_artifacts(
                    check_page, "sessao_inicial", "verificacao_inicial", 1, init_block, base_dir=base_dir
                )
                print("\n" + "!" * 72, file=sys.stderr)
                print("  ❌ [PROTEÇÃO DE CONTA]: Sessão desconectada ou verificação exigida!", file=sys.stderr)
                print(f"  Detalhe: {init_block}", file=sys.stderr)
                print(f"  📸 Diagnóstico salvo em: {os.path.relpath(diag, base_dir)}", file=sys.stderr)
                print("\n  👉 Como resolver:", file=sys.stderr)
                print("     1. Verifique se você está logado no Facebook no Firefox Nightly (sincronizado automaticamente),", file=sys.stderr)
                print("        ou rode: python republicar_tudo.py --login", file=sys.stderr)
                print("     2. Execute o script novamente.", file=sys.stderr)
                print("!" * 72 + "\n", file=sys.stderr)
                sys.exit(2)

            print("  ✓ Sessão ativa, autenticada e sem alertas de restrição!")

            total = len(itens_validos)
            for idx, item_key in enumerate(itens_validos, start=1):
                cfg = ITENS_CONFIG[item_key]
                print("\n" + "#" * 72)
                print(f"  [{idx}/{total}] PROCESSANDO: {cfg['nome'].upper()}")
                print("#" * 72)

                try:
                    res = processar_item(
                        context,
                        base_dir,
                        item_key,
                        dry_run=args.dry_run,
                        fast=args.fast,
                        max_retries=args.max_retries,
                    )
                    resultados.append(res)
                except AccountBlockError as block_err:
                    aborted_by_block = True
                    short_blk = str(block_err).splitlines()[0]
                    resultados.append(
                        {
                            "item": item_key,
                            "nome": cfg["nome"],
                            "status": "BLOQUEIO",
                            "tentativas": 1,
                            "detalhes": short_blk,
                            "elapsed": 0.0,
                        }
                    )
                    for rem_key in itens_validos[idx:]:
                        resultados.append(
                            {
                                "item": rem_key,
                                "nome": ITENS_CONFIG[rem_key]["nome"],
                                "status": "ABORTADO",
                                "tentativas": 0,
                                "detalhes": "Pulado por proteção de conta após alerta da Meta",
                                "elapsed": 0.0,
                            }
                        )
                    break
                except BrowserClosedError as closed_err:
                    print(f"\n  [!] {closed_err} Encerrando o lote imediatamente.")
                    resultados.append(
                        {
                            "item": item_key,
                            "nome": cfg["nome"],
                            "status": "ABORTADO",
                            "tentativas": 1,
                            "detalhes": "Navegador fechado pelo usuário",
                            "elapsed": 0.0,
                        }
                    )
                    for rem_key in itens_validos[idx:]:
                        resultados.append(
                            {
                                "item": rem_key,
                                "nome": ITENS_CONFIG[rem_key]["nome"],
                                "status": "ABORTADO",
                                "tentativas": 0,
                                "detalhes": "Pulado após fechamento do navegador",
                                "elapsed": 0.0,
                            }
                        )
                    break

                if idx < total and not args.dry_run:
                    human_delay(
                        args.delay_min,
                        args.delay_max,
                        f"Aguardando intervalo anti-spam antes do item {idx + 1}/{total}",
                        fast=args.fast,
                    )
        finally:
            try:
                context.close()
            except Exception:
                pass

    total_elapsed = round(time.time() - t_global_start, 1)
    _save_batch_report(base_dir, resultados, total_elapsed, aborted_by_block=aborted_by_block)

    print("\n" + "=" * 72)
    print("                    RELATÓRIO FINAL DA REPUBLICAÇÃO")
    print("=" * 72)
    print(f"{'Item':<16} | {'Status':<11} | {'Tempo':<7} | {'Detalhes'}")
    print("-" * 72)

    sucessos = 0
    falhas = 0
    for r in resultados:
        st = r["status"]
        if st in ("SUCESSO", "DRY-RUN"):
            ico = "✓ "
            if st == "SUCESSO":
                sucessos += 1
        elif st == "ABORTADO":
            ico = "⏭ "
        else:
            ico = "✗ "
            falhas += 1

        status_text = ico + st
        print(f"{r['item']:<16} | {status_text:<11} | {str(r['elapsed']) + 's':<7} | {r['detalhes']}")

    print("-" * 72)
    print(f"Tempo total decorrido: {total_elapsed}s | Sucessos: {sucessos}/{len(itens_validos)}")
    if falhas > 0 or aborted_by_block:
        print(f"Diagnósticos (screenshots/JSON) disponíveis em: {get_logs_dir(base_dir)}")
    print("Verifique seus classificados atualizados em:")
    print("https://www.facebook.com/marketplace/you/selling\n")
    print("=" * 72)

    if aborted_by_block:
        sys.exit(2)
    if falhas > 0:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[!] Operação interrompida manualmente pelo usuário (Ctrl+C).", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"\n[ERRO FATAL]: {e}", file=sys.stderr)
        sys.exit(1)
