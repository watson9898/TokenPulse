# TokenPulse v2.2

Central local para Windows 11 de **monitoramento de cotas, roteamento inteligente multi-IA e economia de tokens (FinOps)** integrando **Antigravity**, **Claude Code**, **OpenCode / DeepSeek** e **Ollama Local** via **MCP (`tokenpulse-mcp`)**.

## Recursos Principais
- **Dashboard Windows 11 + Claude Code**: visual Mica/Glass escuro, 4 abas (Visao Geral, Cotas & Contas, Simulador & Acoes, Hardware & Guia) e graficos SVG 100% offline.
- **Economia Multi-Tier Automatica (`tokenpulse-mcp`)**:
  - **Tier 0**: Cache local (0 tokens)
  - **Tier 1**: Ollama Local gratis (ex.: `qwen2.5:3b`) para SEO, textos em lote e resumo de logs
  - **Tier 2**: DeepSeek / OpenCode para codigo rotineiro e testes
  - **Tier 3/4**: Gemini Pro / Claude reservados para planejamento e revisao cirurgica
- **Icone Dinamico na Bandeja do Windows 11**: muda de cor (verde/amarelo/vermelho), mostra resumo ao passar o mouse e abre o painel sem janelas pretas.
- **Instalador e Desinstalador Nativos**: cria atalhos com icone, inicializacao silenciosa com o Windows e registro em *Painel de Controle -> Programas e Recursos*.
- **Launchers Inteligentes**: `scripts/smart_antigravity.ps1` (seletor interativo de conta com cota ao vivo + `--effort` automatico) e `scripts/smart_claude.ps1` (`--model sonnet --fallback-model haiku`).

## Instalacao Rapida (Windows 11)
1. Tenha **Python 3.11+** (ou `uv`) instalado.
2. Baixe ou clone este repositorio.
3. Execute **`install.bat`** (ou `powershell -ExecutionPolicy Bypass -File scripts\install_tokenpulse.ps1`).
4. Abra o atalho **TokenPulse** na Area de Trabalho ou no Menu Iniciar (`http://127.0.0.1:8765/dashboard`).

## Desinstalacao
Remova normalmente pelo **Painel de Controle -> Programas e Recursos -> TokenPulse**, ou execute `scripts\uninstall_tokenpulse.ps1`.
