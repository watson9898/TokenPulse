<p align="center">
  <img src="assets/central_ia.png" alt="TokenPulse" width="110" />
</p>

<h1 align="center">TokenPulse v3.0 — Inference Control Plane</h1>

<p align="center">
  <img src="https://img.shields.io/badge/pytest-48%20passed-76C494" alt="pytest 48 passed" />
  <img src="https://img.shields.io/badge/Control%20Plane-v3.0%20LinUCB%20%2B%20Fast%20Pool-0068B5" alt="Control Plane v3.0" />
  <img src="https://img.shields.io/badge/Licen%C3%A7a-MIT%20%28100%25%20Gr%C3%A1tis%29-76C494" alt="MIT Free" />
</p>

<p align="center">
  <strong>Control Plane Local de Infer&ecirc;ncia, Roteamento Adaptativo Multi-IA &amp; FinOps para Windows 11 + MCP</strong><br />
  100% gratuito, open-source e sem an&uacute;ncios &bull; Orquestra <strong>Antigravity</strong>, <strong>Claude Code</strong>, <strong>OpenAI Codex</strong>, <strong>Groq LPU</strong>, <strong>NVIDIA NIM</strong>, <strong>Google AI Studio</strong>, <strong>OpenRouter</strong>, <strong>DeepSeek</strong> e <strong>Ollama Local</strong> via MCP (<code>tokenpulse-mcp</code>) e API REST.
</p>

---

## Novidades da v3.0 (De Roteador Simples para Inference Control Plane)

- **Fast Pool Gr&aacute;tis Sub-Segundo (`OpenAICompatiblePoolProvider`)**: conex&atilde;o HTTP keep-alive com failover autom&aacute;tico em `429`, fallback por modelo em `404/400 DEGRADED`, detec&ccedil;&atilde;o de modelos aposentados (`404/410 → MODEL_DEPRECATED`), extra&ccedil;&atilde;o limpa de `<think>`/`reasoning_content`, ranking por lat&ecirc;ncia EMA e sonda de sa&uacute;de em 1 clique:
  - **Groq LPU** (`qwen/qwen3.8-27b` / `openai/gpt-oss-120b` — `~270–700 ms`, `$0`)
  - **NVIDIA NIM** (`poolside/laguna-xs-2.1` para c&oacute;digo r&aacute;pido + **`nvidia/nemotron-3-ultra-550b-a55b`** 550B/55B ativos com **1M contexto** no modo Reasoner e failover autom&aacute;tico para `nvidia/nemotron-3.5-super-vl-120b-a12b` — `$0`)
  - **Google AI Studio** (`gemini-flash-lite-latest` / `gemini-3-flash-preview` — **1M tokens de contexto gr&aacute;tis**)
  - **OpenRouter `:free`** (`openrouter/free` + **`nvidia/nemotron-3-ultra-550b-a55b:free`** no modo Reasoner) + **DeepSeek API** (pay-as-you-go opcional)
- **SecretGuard Autom&aacute;tico (`< 1 ms`)**: detecta chaves de API (`nvapi-`, `sk-`, `gsk_`, `AIza`, `ghp_`, JWTs, PEMs, `.env`) e desvia automaticamente para o **Ollama offline** ou redige credenciais antes de sair para APIs gratuitas na nuvem.
- **Cache em 2 Camadas (Exato SHA-256 + Sem&acirc;ntico Local)**: vetoriza&ccedil;&atilde;o densa pura em Python (zero depend&ecirc;ncias pesadas) com **guarda de invariantes num&eacute;ricos e caminhos de arquivo** (impede que `"15 mm"` acerte cache de `"20 mm"`).
- **Roteador Adaptativo *Disjoint LinUCB* (Contextual Bandit)**: atualiza&ccedil;&atilde;o exata de Sherman-Morrison $O(d^2)$ persistida em SQLite WAL — aprende automaticamente qual tier entrega melhor qualidade/lat&ecirc;ncia sem retrabalho.
- **Verificador Determin&iacute;stico (Zero-LLM) + Escala&ccedil;&atilde;o Especulativa Inteligente**: valida localmente em `< 2 ms` contratos **JSON Schema**, sintaxe **Python AST** e delimitadores de **OpenSCAD/JS/TS/Dart/Kotlin**. Se o Tier 2 r&aacute;pido falhar, escala primeiro para o **Reasoner Gr&aacute;tis (Nemotron 3 Ultra 550B)** injetando o erro exato antes de gastar cota Gemini Pro/Flash.
- **AST Context Diet (Poda Estrutural de C&oacute;digo)**: substitui cortes cegos de string podando fun&ccedil;&otilde;es irrelevantes via `ast` antes de enviar contexto para a nuvem (economia medida de at&eacute; **78%** dos tokens de entrada).
- **Mini-Enxame Paralelo (`POST /v1/swarm/map-reduce`)**: distribui lotes de subtarefas simultaneamente entre Groq + NVIDIA + Google AI Studio + OpenRouter com suporte a modo **Chat** e **Reasoner (Nemotron 3 Ultra 550B)** e verificador determin&iacute;stico.
- **Arena Ao Vivo (`POST /v1/arena/compare` + `/v1/arena/vote`)**: dispara o mesmo prompt em paralelo nos provedores ativos, compara lat&ecirc;ncia + AST + rastro de racioc&iacute;nio lado a lado e treina o Bandit LinUCB com 1 clique.
- **FinOps ROI Honesto (`GET /v1/finops/roi?window=24h|7d|all`)**: taxa real de sucesso, *retry tax*, lat&ecirc;ncia P50/P95, hit rate exato + sem&acirc;ntico, tokens poupados pelo AST Diet e Circuit Breaker adaptativo 3 estados (`CLOSED → OPEN → HALF_OPEN` com backoff exponencial + jitter).
- **MCP como Proxy HTTP do Control Plane**: `tokenpulse-mcp` conversa com o daemon &uacute;nico em `127.0.0.1:8765` (evita disputa SQLite e transmite SSE ao vivo), mantendo 4 ferramentas enxutas e suportando `delegate_code_task(mode="reasoner", preferred_endpoint="nvidia_nim")` para acionar o **Nemotron 3 Ultra 550B** (`$0`) com at&eacute; 32k chars de contexto podado via AST.

---

## Capturas de Tela (Visual Nativo Windows 11 + Control Plane v3)

### Control Plane v3 — Fast Pool Gr&aacute;tis, Bandit LinUCB &amp; FinOps ROI
![TokenPulse v3 Control Plane](docs/screenshots/dashboard-v3-control-plane.png)

### Arena Ao Vivo &amp; Mini-Enxame Paralelo (Map-Reduce $0)
![TokenPulse v3 Arena & Swarm](docs/screenshots/dashboard-v3-arena-swarm.png)

### Central de Cotas Multi-IA &amp; Gr&aacute;ficos por Hora
![TokenPulse Dashboard Overview](docs/screenshots/dashboard-overview.png)

---

## Arquitetura de Economia Multi-Tier

| Camada | Engine / Provedor | Uso T&iacute;pico | Custo / Lat&ecirc;ncia |
|---|---|---|---|
| **Camada 0** | Checkpoint + Cache SHA-256 + Cache Sem&acirc;ntico + AST Diet + SecretGuard | Respostas repetidas/similares, poda de contexto e prote&ccedil;&atilde;o de segredos | `$0` / `9–24 ms` |
| **Tier 1** | **Ollama Local** (`qwen2.5:3b` com Structured Outputs GBNF) | Copy curto, SEO, JSON simples e dados sens&iacute;veis 100% offline | `$0` / `~5 s` |
| **Tier 2** | **Fast Pool Gr&aacute;tis** (Groq → NVIDIA Poolside / **Nemotron 3 Ultra 550B** → AI Studio → OpenRouter) | C&oacute;digo rotineiro, racioc&iacute;nio profundo, testes `pytest`, scripts 3D, logs, Map-Reduce Swarm | `$0` / `0,3–2 s` |
| **Tier 3 / 4** | **Antigravity / Gemini Pro**, **Claude Code**, **OpenAI Codex** | Arquitetura, debugging profundo e revis&atilde;o cir&uacute;rgica final | Cota preservada |

---

## Instala&ccedil;&atilde;o R&aacute;pida (Windows 11)
1. Tenha **Python 3.11+** (ou `uv`) instalado.
2. Baixe o ZIP da [&uacute;ltima Release](../../releases/latest) (ou clone este reposit&oacute;rio).
3. Extraia e execute **`install.bat`**.
4. Abra o atalho **`TokenPulse`** ou **`Central de IAs`** na &Aacute;rea de Trabalho e cole suas chaves gratuitas (Groq, NVIDIA NIM, Google AI Studio, OpenRouter) direto no card **Control Plane v3** (salvas no Cofre do Windows via `keyring`).

## Testes Automatizados
```powershell
pytest tests -q
# 48 passed
```

## Desinstala&ccedil;&atilde;o
Remova pelo **Painel de Controle → Programas e Recursos → TokenPulse**, ou execute `scripts\uninstall_tokenpulse.ps1`.

---

## Apoie este Projeto (100% Gratuito &amp; Sem An&uacute;ncios)

Este projeto &eacute; totalmente **gratuito e completo** — nenhuma funcionalidade &eacute; bloqueada atr&aacute;s de planos pagos.
Se o **TokenPulse** ajudou voc&ecirc; a economizar tokens ou acelerar seu fluxo:

- Deixe uma **estrela (`Star`)** no reposit&oacute;rio para ajudar mais pessoas a encontrarem o projeto.
- **Apoie via Pix (chave aleat&oacute;ria):** `7caa83be-6bbf-4b56-a0cc-1dab62247576`
- **Contato para projetos e consultorias:** `watsonlopes98@gmail.com`
- Conhe&ccedil;a tamb&eacute;m outros aplicativos e jogos 100% sem an&uacute;ncios: [github.com/watson9898](https://github.com/watson9898?tab=repositories)

## Sobre o Autor

Criado por **Watson Lopes**
- **Ci&ecirc;ncias Cont&aacute;beis** (foco em FinOps, controle de custos e efici&ecirc;ncia)
- **Engenharia El&eacute;trica — 10&ordm; per&iacute;odo** (automa&ccedil;&atilde;o, sistemas, CAD/impress&atilde;o 3D e desenvolvimento de software/apps)
- **GitHub:** [github.com/watson9898](https://github.com/watson9898)
