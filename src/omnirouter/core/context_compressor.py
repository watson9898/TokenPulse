from __future__ import annotations

import ast
import re
from dataclasses import dataclass

from omnirouter.providers.base import estimate_tokens

_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{2,}")


@dataclass
class CompressionResult:
    text: str
    tokens_before: int
    tokens_after: int
    tokens_saved: int
    strategy: str
    compression_ratio: float


def _extract_focus_identifiers(instruction: str) -> set[str]:
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "para", "com",
        "uma", "que", "por", "como", "fazer", "criar", "corrigir", "arquivo",
        "funcao", "classe", "codigo", "python", "teste", "testes", "implementar",
    }
    return {
        w.lower()
        for w in _WORD_RE.findall(instruction or "")
        if w.lower() not in stop
    }


def _compress_python_ast(
    source: str, focus_terms: set[str], max_chars: int
) -> str | None:
    """Poda estrutural via AST: preserva imports, assinaturas, docstrings e funcoes relevantes ao foco."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    lines = source.splitlines()
    keep_ranges: list[tuple[int, int]] = []
    collapsed_blocks: list[tuple[int, int, str]] = []

    def is_relevant(node: ast.AST, node_src: str) -> bool:
        if not focus_terms:
            return False
        name = str(getattr(node, "name", "")).lower()
        if any(term in name for term in focus_terms):
            return True
        low = node_src.lower()
        return sum(1 for term in focus_terms if term in low) >= 2

    def visit_body(body: list[ast.stmt]) -> None:
        for stmt in body:
            start = getattr(stmt, "lineno", 1)
            end = getattr(stmt, "end_lineno", start)
            span = end - start + 1

            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node_src = "\n".join(lines[start - 1 : end])
                if span > 14 and not is_relevant(stmt, node_src):
                    # Preserva assinatura + docstring (se houver), colapsa o corpo
                    first_stmt = stmt.body[0] if stmt.body else None
                    header_end = start
                    if (
                        first_stmt is not None
                        and isinstance(first_stmt, ast.Expr)
                        and isinstance(getattr(first_stmt, "value", None), ast.Constant)
                        and isinstance(first_stmt.value.value, str)
                    ):
                        header_end = getattr(first_stmt, "end_lineno", start)
                    else:
                        # Acha linha do ':' que fecha a assinatura
                        for idx in range(start - 1, min(end, start + 6)):
                            if lines[idx].rstrip().endswith(":"):
                                header_end = idx + 1
                                break
                    if end > header_end + 1:
                        indent = " " * (stmt.col_offset + 4)
                        omitted = end - header_end
                        collapsed_blocks.append(
                            (
                                header_end + 1,
                                end,
                                f"{indent}...  # <{omitted} linhas omitidas pelo AST Diet (L{header_end + 1}-L{end})>",
                            )
                        )
                        continue
            elif isinstance(stmt, ast.ClassDef):
                visit_body(stmt.body)
                continue
            keep_ranges.append((start, end))

    visit_body(tree.body)
    if not collapsed_blocks:
        return None

    collapsed_blocks.sort(key=lambda b: b[0])
    out_lines: list[str] = []
    skip_until = -1
    block_by_start = {b[0]: b for b in collapsed_blocks}

    for lineno, line in enumerate(lines, start=1):
        if lineno <= skip_until:
            continue
        if lineno in block_by_start:
            _, end_ln, stub = block_by_start[lineno]
            out_lines.append(stub)
            skip_until = end_ln
        else:
            out_lines.append(line)

    compressed = "\n".join(out_lines)
    if len(compressed) > max_chars:
        half = max_chars // 2 - 40
        compressed = (
            compressed[:half]
            + f"\n# ... <miolo truncado pelo TokenPulse Context Diet> ...\n"
            + compressed[-half:]
        )
    return compressed


def _compress_generic_text(text: str, focus_terms: set[str], max_chars: int) -> str:
    """Compacta texto/codigo generico deduplicando linhas repetidas e preservando blocos de erro/foco."""
    lines = text.splitlines()
    deduped: list[str] = []
    repeat_count = 0
    prev_norm = ""

    for line in lines:
        norm = re.sub(r"\d+", "<N>", line.strip())
        if norm and norm == prev_norm:
            repeat_count += 1
            continue
        if repeat_count > 0:
            deduped.append(f"  [... linha similar repetida {repeat_count}x omitida ...]")
            repeat_count = 0
        deduped.append(line)
        prev_norm = norm
    if repeat_count > 0:
        deduped.append(f"  [... linha similar repetida {repeat_count}x omitida ...]")

    joined = "\n".join(deduped)
    if len(joined) <= max_chars:
        return joined

    # Seleciona cabecalho + linhas com termos de foco + rodape
    head = deduped[:40]
    tail = deduped[-40:]
    middle = deduped[40:-40]
    selected_mid: list[str] = []
    for idx, ln in enumerate(middle):
        low = ln.lower()
        if any(t in low for t in focus_terms) or any(
            k in low for k in ("error", "exception", "traceback", "failed", "def ", "class ", "function ", "export ")
        ):
            selected_mid.append(f"L{idx + 41}: {ln}")
            if len("\n".join(selected_mid)) > max_chars // 2:
                break

    parts = [
        "\n".join(head),
        f"\n... <{max(0, len(middle) - len(selected_mid))} linhas de baixo sinal compactadas> ...\n",
        "\n".join(selected_mid),
        "\n... <fim do recorte> ...\n",
        "\n".join(tail),
    ]
    result = "\n".join(p for p in parts if p)
    if len(result) > max_chars:
        half = max_chars // 2 - 30
        result = result[:half] + "\n... <truncado> ...\n" + result[-half:]
    return result


def compress_context(
    context: str,
    instruction: str = "",
    language: str = "",
    max_chars: int = 10000,
) -> CompressionResult:
    """Aplica Token Diet estrutural (AST para Python; deduplicacao + recorte semantico para demais)."""
    raw = context or ""
    tok_before = estimate_tokens(raw)
    if not raw or len(raw) <= max_chars:
        # Mesmo abaixo do limite, colapsa linhas identicas repetidas em logs enormes
        if raw.count("\n") > 40:
            focus = _extract_focus_identifiers(instruction)
            if language.lower() in ("py", "python") or ("def " in raw and "import " in raw):
                ast_comp = _compress_python_ast(raw, focus, max_chars)
                if ast_comp and len(ast_comp) < int(len(raw) * 0.85):
                    tok_after = estimate_tokens(ast_comp)
                    return CompressionResult(
                        text=ast_comp,
                        tokens_before=tok_before,
                        tokens_after=tok_after,
                        tokens_saved=max(0, tok_before - tok_after),
                        strategy="python_ast_pruning",
                        compression_ratio=round(tok_after / max(1, tok_before), 3),
                    )
        return CompressionResult(
            text=raw,
            tokens_before=tok_before,
            tokens_after=tok_before,
            tokens_saved=0,
            strategy="passthrough",
            compression_ratio=1.0,
        )

    focus = _extract_focus_identifiers(instruction)
    lang_low = language.lower().strip()
    is_python = lang_low in ("py", "python") or (
        not lang_low and ("def " in raw or "class " in raw) and "import " in raw
    )

    if is_python:
        ast_comp = _compress_python_ast(raw, focus, max_chars)
        if ast_comp is not None:
            tok_after = estimate_tokens(ast_comp)
            return CompressionResult(
                text=ast_comp,
                tokens_before=tok_before,
                tokens_after=tok_after,
                tokens_saved=max(0, tok_before - tok_after),
                strategy="python_ast_pruning",
                compression_ratio=round(tok_after / max(1, tok_before), 3),
            )

    gen_comp = _compress_generic_text(raw, focus, max_chars)
    tok_after = estimate_tokens(gen_comp)
    return CompressionResult(
        text=gen_comp,
        tokens_before=tok_before,
        tokens_after=tok_after,
        tokens_saved=max(0, tok_before - tok_after),
        strategy="signal_dedup_pruning",
        compression_ratio=round(tok_after / max(1, tok_before), 3),
    )
