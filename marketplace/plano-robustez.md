# Plano de Robustez — Republicador Facebook Marketplace

## Goal
Tornar a exclusão e republicação no Facebook Marketplace resiliente a janelas minimizadas/encobertas, falhas parciais no meio do formulário, mudanças sutis de UI e checkpoints da Meta.

## Tasks
- [x] Task 1: Desativar suspensão em segundo plano (`window_occlusion_tracking` / throttling) e validar lock do `.fb_profile` em `republicar_marketplace.py` → Verify: `create_stealth_browser_context` configura prefs anti-oclusão e timeouts padrão.
- [x] Task 2: Implementar detecção imediata de bloqueio/checkpoint/rate-limit (`AccountBlockError` + `verify_account_health`) → Verify: testes unitários simulando URLs/textos de bloqueio disparam `AccountBlockError`.
- [x] Task 3: Fortalecer interações DOM (`_safe_scroll`, `_safe_click`, `_safe_fill`, `open_clean_page`, limpeza `finally` de imagens, fluxo 1 ou 2 etapas de publicação e confirmação pós-envio) → Verify: campos opcionais isolados e rotação de categoria salva apenas após publicar.
- [x] Task 4: Implementar `republish_item_resilient` (até 3 tentativas em aba limpa, retomando só da etapa pendente) + diagnóstico automático em `logs/` → Verify: se excluir na tentativa 1 e falhar ao publicar, tentativa 2 apenas publica.
- [x] Task 5: Unificar `republicar_marketplace.py` (individual) e `republicar_tudo.py` (lote) com `.fb_profile`, modo visível padrão e parada imediata em `AccountBlockError` → Verify: `python republicar_marketplace.py --help` e `python republicar_tudo.py --help`.
- [x] Task 6: Criar suíte de testes unitários (`tests/test_robustness.py`) e validar lint/compilação → Verify: `python -m unittest discover -s tests -v` passa 100%.

## Done When
- [x] Janela minimizada/encoberta não trava cliques no Firefox.
- [x] Falha após excluir anúncio retoma direto na publicação em aba limpa (sem perder anúncio).
- [x] Checkpoint ou rate-limit interrompe o lote na hora sem insistir.
- [x] Logs e screenshots são gravados em `logs/` em caso de erro.
- [x] Todos os testes unitários e validações de sintaxe passam sem erros.
