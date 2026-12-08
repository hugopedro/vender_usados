#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Autonomous OLX republisher for the smartphone ad only ('celular').

Reuses the existing OLX quota check and republishing pipeline from
republicar_tudo.py / republicar_anuncio.py without interactive prompts,
blocking execution automatically if the monthly free quota (5/month) is exhausted.
"""

import argparse
import os
import sys
import time
import warnings
from typing import Any

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)


def configure_console_utf8() -> None:
    """Configure UTF-8 output encoding on Windows consoles."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass


configure_console_utf8()
warnings.filterwarnings("ignore")

from republicar_anuncio import (
    ITENS_CONFIG,
    display_quota_report,
    extract_olx_cookies,
    find_firefox_profile,
    find_olx_base_dir,
    get_item_quota_status,
    get_scraper,
)
from republicar_tudo import processar_item_olx

TARGET_ITEM = "celular"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Republicar automaticamente apenas o anúncio do celular na OLX, "
            "sem confirmação s/N e com bloqueio de cota mensal."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Apenas verifica a identificação do anúncio e a cota do celular sem excluir ou publicar nada.",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Desativar pausas humanizadas (modo rápido).",
    )
    parser.add_argument(
        "--cotas",
        action="store_true",
        help="Exibir apenas o relatório de cotas mensais e sair.",
    )
    return parser.parse_args(argv)


def print_header(item_name: str, dry_run: bool, quota: dict[str, Any]) -> None:
    """Print execution banner with mode and quota summary."""
    mode_label = "DRY-RUN (Simulação)" if dry_run else "EXECUÇÃO REAL (Sem confirmações)"
    print("=" * 72)
    print("           REPUBLICADOR INDIVIDUAL - OLX (APENAS CELULAR)")
    print("=" * 72)
    print(f"Modo: {mode_label}")
    print(f"Item: {item_name}")
    print(
        f"Cota mensal ({quota['mes_nome']}): "
        f"{quota['usados']}/{quota['limite']} usados ({quota['restantes']} restantes)"
    )
    print("Proteção: Execução bloqueada automaticamente se a cota estiver zerada.")
    print("=" * 72)


def print_summary(result: dict[str, Any], total_elapsed: float) -> None:
    """Print final execution summary matching republicar_tudo.py format."""
    status_icon = "✓ " if result["status"] in ("SUCESSO", "DRY-RUN") else "✗ "
    status_text = status_icon + result["status"]
    succeeded = 1 if result["status"] == "SUCESSO" else 0

    print("\n" + "=" * 72)
    print("                 RELATÓRIO FINAL DA REPUBLICAÇÃO (OLX)")
    print("=" * 72)
    print(f"{'Item':<12} | {'Status':<15} | {'Tempo':<7} | {'Detalhes'}")
    print("-" * 72)
    print(
        f"{result['item'].capitalize():<12} | {status_text:<15} | "
        f"{str(result['elapsed']) + 's':<7} | {result['detalhes']}"
    )
    print("-" * 72)
    print(f"Tempo total decorrido: {total_elapsed}s | Sucessos: {succeeded}/1")
    print("Verifique seu anúncio atualizado em:")
    print("https://conta.olx.com.br/anuncios/publicados\n")
    print("=" * 72)


def build_quota_exhausted_result(item_name: str, quota: dict[str, Any]) -> dict[str, Any]:
    """Build standard result payload when monthly free quota is exhausted."""
    return {
        "item": TARGET_ITEM,
        "nome": item_name,
        "status": "COTA ESGOTADA",
        "detalhes": f"0/{quota['limite']} restantes este mês",
        "ad_id": None,
        "elapsed": 0.0,
    }


def run_celular_republish(
    base_dir: str,
    dry_run: bool = False,
    fast: bool = False,
) -> dict[str, Any]:
    """Load active Firefox session and republish only the smartphone ad."""
    cfg = ITENS_CONFIG[TARGET_ITEM]
    quota = get_item_quota_status(base_dir, TARGET_ITEM)

    print_header(cfg["nome"], dry_run, quota)

    if quota["restantes"] <= 0:
        print(
            f"\n  ⚠️ Limite gratuito mensal esgotado para '{TARGET_ITEM}' "
            f"(0/{quota['limite']} restantes). Operação bloqueada para evitar cobrança."
        )
        return build_quota_exhausted_result(cfg["nome"], quota)

    print("\n[Início] Localizando sessão ativa do Firefox Nightly...")
    profile = find_firefox_profile()
    print(f"  Perfil: {os.path.basename(profile)}")

    cookies = extract_olx_cookies(profile)
    print(f"  Cookies OLX carregados: {len(cookies)} cookies")

    scraper = get_scraper()

    print("\n" + "#" * 72)
    print(f"  [1/1] PROCESSANDO: {cfg['nome'].upper()}")
    print("#" * 72)

    try:
        return processar_item_olx(
            scraper,
            cookies,
            base_dir,
            TARGET_ITEM,
            dry_run=dry_run,
            fast=fast,
        )
    except Exception as exc:
        print(f"\n  [!] ERRO ao processar '{TARGET_ITEM}': {exc}")
        return {
            "item": TARGET_ITEM,
            "nome": cfg["nome"],
            "status": "FALHA",
            "detalhes": str(exc),
            "ad_id": None,
            "elapsed": 0.0,
        }


def main(argv: list[str] | None = None) -> int:
    """Entry point for CLI execution."""
    args = parse_args(argv)
    base_dir = find_olx_base_dir()

    if args.cotas:
        display_quota_report(base_dir)
        return 0

    t_start = time.time()
    result = run_celular_republish(base_dir, dry_run=args.dry_run, fast=args.fast)
    total_elapsed = round(time.time() - t_start, 1)

    print_summary(result, total_elapsed)
    return 1 if result["status"] == "FALHA" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\n[ERRO FATAL]: {exc}", file=sys.stderr)
        sys.exit(1)
