from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from typing import Any

_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_+-]*)\s*\n(.*?)```", re.DOTALL)


@dataclass
class VerificationResult:
    passed: bool
    gate: str
    error_detail: str | None = None
    parsed_json: Any | None = None


def _extract_json_candidate(raw: str) -> Any | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    try:
        return json.loads(text)
    except Exception:
        # Tenta extrair primeiro objeto/array JSON delimitado
        start_obj = text.find("{")
        start_arr = text.find("[")
        starts = [s for s in (start_obj, start_arr) if s >= 0]
        if not starts:
            return None
        s0 = min(starts)
        end_char = "}" if text[s0] == "{" else "]"
        e0 = text.rfind(end_char)
        if e0 > s0:
            try:
                return json.loads(text[s0 : e0 + 1])
            except Exception:
                return None
        return None


def _validate_json_schema(data: Any, schema: dict[str, Any], path: str = "$") -> str | None:
    """Validador deterministico leve de JSON Schema (type, required, enum, items, properties)."""
    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(data, dict):
            return f"{path}: esperado object, recebido {type(data).__name__}"
        for req_key in schema.get("required", []):
            if req_key not in data:
                return f"{path}: campo obrigatorio ausente '{req_key}'"
        props = schema.get("properties", {})
        for k, subschema in props.items():
            if k in data and isinstance(subschema, dict):
                err = _validate_json_schema(data[k], subschema, f"{path}.{k}")
                if err:
                    return err
    elif expected_type == "array":
        if not isinstance(data, list):
            return f"{path}: esperado array, recebido {type(data).__name__}"
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(data[:50]):
                err = _validate_json_schema(item, item_schema, f"{path}[{idx}]")
                if err:
                    return err
    elif expected_type == "string":
        if not isinstance(data, str):
            return f"{path}: esperado string, recebido {type(data).__name__}"
    elif expected_type == "integer":
        if not isinstance(data, int) or isinstance(data, bool):
            return f"{path}: esperado integer, recebido {type(data).__name__}"
    elif expected_type == "number":
        if not isinstance(data, (int, float)) or isinstance(data, bool):
            return f"{path}: esperado number, recebido {type(data).__name__}"
    elif expected_type == "boolean":
        if not isinstance(data, bool):
            return f"{path}: esperado boolean, recebido {type(data).__name__}"

    enum_vals = schema.get("enum")
    if isinstance(enum_vals, list) and data not in enum_vals:
        return f"{path}: valor {data!r} fora do enum permitido {enum_vals!r}"
    return None


def _verify_balanced_delimiters(code: str) -> str | None:
    """Valida balanceamento de (), {}, [] ignorando literais string e comentarios de linha."""
    stack: list[tuple[str, int]] = []
    pairs = {")": "(", "}": "{", "]": "["}
    in_str: str | None = None
    escaped = False

    for lineno, line in enumerate(code.splitlines(), start=1):
        i = 0
        while i < len(line):
            ch = line[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                break
            if ch in ('"', "'"):
                in_str = ch
                i += 1
                continue
            if ch in "({[":
                stack.append((ch, lineno))
            elif ch in ")}]":
                if not stack or stack[-1][0] != pairs[ch]:
                    return f"Delimitador '{ch}' inesperado na linha {lineno}."
                stack.pop()
            i += 1
    if in_str:
        return f"String literal ({in_str}) nao fechada."
    if stack:
        opener, ln = stack[-1]
        return f"Delimitador '{opener}' aberto na linha {ln} nao foi fechado."
    return None


def verify_response_deterministically(
    *,
    text: str,
    response_schema: dict[str, Any] | None = None,
    language: str = "",
    pipeline_tag: str | None = None,
) -> VerificationResult:
    """Zero-LLM Verification Gate: valida JSON Schema, Python AST ou delimitadores de codigo em < 2ms."""
    raw = (text or "").strip()
    if not raw:
        return VerificationResult(passed=False, gate="non_empty", error_detail="Resposta vazia do modelo.")

    # 1. Contrato JSON Schema
    if response_schema is not None:
        parsed = _extract_json_candidate(raw)
        if parsed is None:
            return VerificationResult(
                passed=False,
                gate="json_schema",
                error_detail="Saida nao contem JSON sintaticamente valido.",
            )
        err = _validate_json_schema(parsed, response_schema)
        if err:
            return VerificationResult(
                passed=False,
                gate="json_schema",
                error_detail=f"Violacao de contrato JSON Schema: {err}",
            )
        return VerificationResult(passed=True, gate="json_schema", parsed_json=parsed)

    # 2. Blocos de codigo Python (ou linguagem explicitamente python)
    lang = (language or "").strip().lower()
    blocks = _FENCED_BLOCK_RE.findall(raw)
    py_blocks = [code for b_lang, code in blocks if b_lang.lower() in ("py", "python")]

    if py_blocks:
        for idx, code in enumerate(py_blocks, start=1):
            try:
                ast.parse(code)
            except SyntaxError as exc:
                return VerificationResult(
                    passed=False,
                    gate="python_ast",
                    error_detail=f"Bloco Python #{idx} com SyntaxError na linha {exc.lineno}: {exc.msg}",
                )
        return VerificationResult(passed=True, gate="python_ast")

    if lang in ("py", "python") and not blocks:
        # Se a resposta inteira parece codigo Python puro
        if any(tok in raw for tok in ("def ", "class ", "import ", "return ")):
            try:
                ast.parse(raw)
            except SyntaxError as exc:
                return VerificationResult(
                    passed=False,
                    gate="python_ast",
                    error_detail=f"Codigo Python com SyntaxError na linha {exc.lineno}: {exc.msg}",
                )
            return VerificationResult(passed=True, gate="python_ast")

    # 3. OpenSCAD / JS / TS / Dart / Kotlin / C-like: balanceamento de delimitadores
    brace_langs = {"openscad", "scad", "js", "javascript", "ts", "typescript", "dart", "kotlin", "c", "cpp", "java"}
    code_blocks = [code for b_lang, code in blocks if b_lang.lower() in brace_langs]
    if code_blocks:
        for idx, code in enumerate(code_blocks, start=1):
            err = _verify_balanced_delimiters(code)
            if err:
                return VerificationResult(
                    passed=False,
                    gate="delimiter_balance",
                    error_detail=f"Bloco de codigo #{idx}: {err}",
                )
        return VerificationResult(passed=True, gate="delimiter_balance")

    if lang in brace_langs or (pipeline_tag and "stl" in pipeline_tag.lower()):
        if "{" in raw or "(" in raw:
            err = _verify_balanced_delimiters(raw)
            if err:
                return VerificationResult(passed=False, gate="delimiter_balance", error_detail=err)
            return VerificationResult(passed=True, gate="delimiter_balance")

    return VerificationResult(passed=True, gate="none")
