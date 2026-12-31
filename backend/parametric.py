"""Parametric OpenSCAD (.scad) and Python OCP (.pycad) B-Rep compiler, evaluator & exporter."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

MAX_EXTRACTED_PARAMS = 30
MAX_LOOP_ITERATIONS = 5000
MAX_SCAD_OPS = 25_000
DEFAULT_SCAD_TIMEOUT_SEC = 8.0
MAX_PARAMETRIC_SOURCE_BYTES = 256 * 1024
_VALID_OPENSCAD_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ScadCompileError(ValueError):
    """Raised when OpenSCAD source cannot be parsed or compiled to an OCP B-Rep shape."""


# ---------------------------------------------------------------------------
# Type coercion & parameter helpers
# ---------------------------------------------------------------------------


def _param_entry(name: str, value: bool | int | float | str) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"name": name, "value": value, "type": "boolean"}
    if isinstance(value, (int, float)):
        return {"name": name, "value": value, "type": "number"}
    if isinstance(value, str):
        return {"name": name, "value": value, "type": "string"}
    raise TypeError(f"Unsupported scalar parameter type for '{name}': {type(value).__name__}")


def _coerce_override(raw: Any, default_val: Any) -> Any:
    if isinstance(default_val, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off"):
                return False
        return bool(raw)

    if isinstance(default_val, (int, float)):
        if isinstance(raw, bool):
            return int(raw)
        if isinstance(raw, int):
            return float(raw) if isinstance(default_val, float) else raw
        if isinstance(raw, float):
            if isinstance(default_val, int) and raw.is_integer():
                return int(raw)
            return raw
        if isinstance(raw, str):
            s = raw.strip()
            try:
                fval = float(s)
            except ValueError:
                return default_val
            if isinstance(default_val, int) and fval.is_integer() and "." not in s and "e" not in s.lower():
                return int(fval)
            if isinstance(default_val, int) and fval.is_integer():
                return int(fval)
            return fval
        return default_val

    if isinstance(default_val, str):
        return str(raw)

    return raw


def _apply_overrides_to_params(
    params: list[dict[str, Any]],
    overrides: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not overrides:
        return [dict(p) for p in params]
    effective: list[dict[str, Any]] = []
    for p in params:
        item = dict(p)
        name = item["name"]
        if name in overrides and overrides[name] is not None:
            item["value"] = _coerce_override(overrides[name], item["value"])
        effective.append(item)
    return effective


# ---------------------------------------------------------------------------
# Lexer for OpenSCAD subset
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Token:
    kind: str
    val: Any
    pos: int


_TWO_CHAR_OPS = {"==", "!=", "<=", ">=", "&&", "||"}
_ONE_CHAR_OPS = {"+", "-", "*", "/", "%", "^", "<", ">", "!", "?", ":", "=", "#", "~"}
_DELIMS = {"(", ")", "[", "]", "{", "}", ",", ";"}
_KEYWORDS = {"true", "false", "undef", "module", "function", "if", "else", "for", "intersection_for", "let", "each"}


def _tokenize_scad(code: str) -> list[_Token]:
    tokens: list[_Token] = []
    n = len(code)
    i = 0
    while i < n:
        ch = code[i]
        if ch.isspace():
            i += 1
            continue
        # Single-line comment
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            i += 2
            while i < n and code[i] != "\n":
                i += 1
            continue
        # Block comment
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end = code.find("*/", i + 2)
            if end == -1:
                raise ScadCompileError("Unterminated /* ... */ block comment")
            i = end + 2
            continue
        # Numeric literal
        if ch.isdigit() or (ch == "." and i + 1 < n and code[i + 1].isdigit()):
            start = i
            has_dot = False
            if code[i] == ".":
                has_dot = True
                i += 1
            while i < n and code[i].isdigit():
                i += 1
            if not has_dot and i < n and code[i] == ".":
                has_dot = True
                i += 1
                while i < n and code[i].isdigit():
                    i += 1
            has_exp = False
            if i < n and code[i] in ("e", "E"):
                has_exp = True
                i += 1
                if i < n and code[i] in ("+", "-"):
                    i += 1
                exp_start = i
                while i < n and code[i].isdigit():
                    i += 1
                if i == exp_start:
                    raise ScadCompileError(f"Invalid float exponent near offset {start}")
            raw_num = code[start:i]
            num_val: int | float = float(raw_num) if (has_dot or has_exp) else int(raw_num)
            tokens.append(_Token("NUMBER", num_val, start))
            continue
        # String literal
        if ch == '"':
            start = i
            i += 1
            chars: list[str] = []
            while i < n and code[i] != '"':
                if code[i] == "\\" and i + 1 < n:
                    esc = code[i + 1]
                    esc_map = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
                    chars.append(esc_map.get(esc, esc))
                    i += 2
                else:
                    chars.append(code[i])
                    i += 1
            if i >= n:
                raise ScadCompileError(f"Unterminated string literal at offset {start}")
            i += 1
            tokens.append(_Token("STRING", "".join(chars), start))
            continue
        # Identifier or keyword
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            i += 1
            while i < n and (code[i].isalnum() or code[i] in ("_", "$")):
                i += 1
            ident = code[start:i]
            if ident in ("include", "use"):
                j = i
                while j < n and code[j].isspace():
                    j += 1
                if j < n and code[j] == "<":
                    close = code.find(">", j + 1)
                    if close == -1:
                        raise ScadCompileError(f"Unterminated {ident} <...> directive")
                    inc_path = code[j + 1 : close].strip()
                    i = close + 1
                    if i < n and code[i] == ";":
                        i += 1
                    tokens.append(_Token(ident.upper(), inc_path, start))
                    continue
            if ident in _KEYWORDS:
                tokens.append(_Token("KW", ident, start))
            else:
                tokens.append(_Token("IDENT", ident, start))
            continue
        # Dot operator
        if ch == ".":
            tokens.append(_Token("DOT", ".", i))
            i += 1
            continue
        # Two-char operators
        if i + 1 < n and code[i : i + 2] in _TWO_CHAR_OPS:
            tokens.append(_Token("OP", code[i : i + 2], i))
            i += 2
            continue
        # One-char operators
        if ch in _ONE_CHAR_OPS:
            tokens.append(_Token("OP", ch, i))
            i += 1
            continue
        # Delimiters
        if ch in _DELIMS:
            tokens.append(_Token(ch, ch, i))
            i += 1
            continue
        raise ScadCompileError(f"Unexpected character {ch!r} at offset {i}")

    tokens.append(_Token("EOF", None, n))
    return tokens


# ---------------------------------------------------------------------------
# AST Nodes for OpenSCAD subset
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _LiteralExpr:
    value: Any


@dataclass(slots=True)
class _VarExpr:
    name: str


@dataclass(slots=True)
class _UnaryExpr:
    op: str
    operand: Any


@dataclass(slots=True)
class _BinaryExpr:
    op: str
    left: Any
    right: Any


@dataclass(slots=True)
class _TernaryExpr:
    cond: Any
    then_expr: Any
    else_expr: Any


@dataclass(slots=True)
class _ListExpr:
    items: list[Any]


@dataclass(slots=True)
class _ListCompForExpr:
    bindings: list[tuple[str, Any]]
    cond: Any | None
    body: Any


@dataclass(slots=True)
class _RangeExpr:
    start: Any
    step: Any | None
    end: Any


@dataclass(slots=True)
class _IndexExpr:
    target: Any
    index: Any


@dataclass(slots=True)
class _AttrExpr:
    target: Any
    attr: str


@dataclass(slots=True)
class _CallExpr:
    name: str
    pos_args: list[Any]
    kw_args: list[tuple[str, Any]]


@dataclass(slots=True)
class _LetExpr:
    bindings: list[tuple[str, Any]]
    body: Any


@dataclass(slots=True)
class _EmptyStmt:
    pass


@dataclass(slots=True)
class _DisabledStmt:
    pass


@dataclass(slots=True)
class _AssignStmt:
    name: str
    expr: Any


@dataclass(slots=True)
class _FunctionDefStmt:
    name: str
    params: list[tuple[str, Any | None]]
    expr: Any


@dataclass(slots=True)
class _ModuleDefStmt:
    name: str
    params: list[tuple[str, Any | None]]
    body: Any


@dataclass(slots=True)
class _BlockStmt:
    stmts: list[Any]


@dataclass(slots=True)
class _IfStmt:
    cond: Any
    then_branch: Any
    else_branch: Any | None


@dataclass(slots=True)
class _ForStmt:
    bindings: list[tuple[str, Any]]
    body: Any
    intersect: bool = False


@dataclass(slots=True)
class _LetStmt:
    bindings: list[tuple[str, Any]]
    body: Any


@dataclass(slots=True)
class _ModuleCallStmt:
    name: str
    pos_args: list[Any]
    kw_args: list[tuple[str, Any]]
    child: Any | None


# ---------------------------------------------------------------------------
# Recursive-Descent Parser
# ---------------------------------------------------------------------------


class _ScadParser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.idx = 0

    def cur(self) -> _Token:
        return self.tokens[self.idx]

    def peek(self, offset: int = 1) -> _Token:
        pos = min(self.idx + offset, len(self.tokens) - 1)
        return self.tokens[pos]

    def advance(self) -> _Token:
        tok = self.tokens[self.idx]
        if self.idx < len(self.tokens) - 1:
            self.idx += 1
        return tok

    def expect(self, kind: str, val: Any = None) -> _Token:
        tok = self.cur()
        if tok.kind != kind or (val is not None and tok.val != val):
            expected = f"{kind}({val!r})" if val is not None else kind
            raise ScadCompileError(f"Expected {expected}, got {tok.kind}({tok.val!r}) at offset {tok.pos}")
        return self.advance()

    def parse_program(self) -> list[Any]:
        stmts: list[Any] = []
        while self.cur().kind != "EOF":
            if self.cur().kind in ("INCLUDE", "USE"):
                self.advance()
                continue
            stmts.append(self.parse_stmt())
        return stmts

    def parse_param_defs(self) -> list[tuple[str, Any | None]]:
        self.expect("(")
        params: list[tuple[str, Any | None]] = []
        while self.cur().kind != ")":
            name_tok = self.expect("IDENT")
            default_expr = None
            if self.cur().kind == "OP" and self.cur().val == "=":
                self.advance()
                default_expr = self.parse_expr()
            params.append((name_tok.val, default_expr))
            if self.cur().kind == ",":
                self.advance()
            else:
                break
        self.expect(")")
        return params

    def parse_call_args(self) -> tuple[list[Any], list[tuple[str, Any]]]:
        self.expect("(")
        pos_args: list[Any] = []
        kw_args: list[tuple[str, Any]] = []
        while self.cur().kind != ")":
            if self.cur().kind == "IDENT" and self.peek().kind == "OP" and self.peek().val == "=":
                key = self.advance().val
                self.advance()  # '='
                kw_args.append((key, self.parse_expr()))
            else:
                pos_args.append(self.parse_expr())
            if self.cur().kind == ",":
                self.advance()
            else:
                break
        self.expect(")")
        return pos_args, kw_args

    def parse_bindings_parens(self) -> list[tuple[str, Any]]:
        self.expect("(")
        bindings: list[tuple[str, Any]] = []
        while self.cur().kind != ")":
            name_tok = self.expect("IDENT")
            self.expect("OP", "=")
            expr = self.parse_expr()
            bindings.append((name_tok.val, expr))
            if self.cur().kind == ",":
                self.advance()
            else:
                break
        self.expect(")")
        return bindings

    def parse_stmt(self) -> Any:
        tok = self.cur()
        if tok.kind in ("INCLUDE", "USE"):
            self.advance()
            return _EmptyStmt()
        if tok.kind == ";":
            self.advance()
            return _EmptyStmt()
        if tok.kind == "{":
            self.advance()
            stmts: list[Any] = []
            while self.cur().kind != "}":
                if self.cur().kind == "EOF":
                    raise ScadCompileError("Unterminated '{' block")
                stmts.append(self.parse_stmt())
            self.expect("}")
            return _BlockStmt(stmts)
        # OpenSCAD prefix modifiers (* disable, # debug, % background, ! root)
        if tok.kind == "OP" and tok.val in ("*", "#", "%", "!"):
            mod = self.advance().val
            inner = self.parse_stmt()
            if mod == "*":
                return _DisabledStmt()
            return inner
        if tok.kind == "KW":
            if tok.val == "module":
                self.advance()
                name = self.expect("IDENT").val
                params = self.parse_param_defs()
                body = self.parse_stmt()
                return _ModuleDefStmt(name, params, body)
            if tok.val == "function":
                self.advance()
                name = self.expect("IDENT").val
                params = self.parse_param_defs()
                self.expect("OP", "=")
                expr = self.parse_expr()
                self.expect(";")
                return _FunctionDefStmt(name, params, expr)
            if tok.val == "if":
                self.advance()
                self.expect("(")
                cond = self.parse_expr()
                self.expect(")")
                then_branch = self.parse_stmt()
                else_branch = None
                if self.cur().kind == "KW" and self.cur().val == "else":
                    self.advance()
                    else_branch = self.parse_stmt()
                return _IfStmt(cond, then_branch, else_branch)
            if tok.val in ("for", "intersection_for"):
                is_inter = tok.val == "intersection_for"
                self.advance()
                bindings = self.parse_bindings_parens()
                body = self.parse_stmt()
                return _ForStmt(bindings, body, intersect=is_inter)
            if tok.val == "let":
                self.advance()
                bindings = self.parse_bindings_parens()
                body = self.parse_stmt()
                return _LetStmt(bindings, body)
        if tok.kind == "IDENT":
            if self.peek().kind == "OP" and self.peek().val == "=":
                name = self.advance().val
                self.advance()  # '='
                expr = self.parse_expr()
                self.expect(";")
                return _AssignStmt(name, expr)
            if self.peek().kind == "(":
                name = self.advance().val
                pos_args, kw_args = self.parse_call_args()
                if self.cur().kind == ";":
                    self.advance()
                    return _ModuleCallStmt(name, pos_args, kw_args, None)
                child = self.parse_stmt()
                return _ModuleCallStmt(name, pos_args, kw_args, child)
        raise ScadCompileError(f"Unexpected token {tok.kind}({tok.val!r}) at offset {tok.pos}")

    def parse_expr(self) -> Any:
        return self.parse_ternary()

    def parse_ternary(self) -> Any:
        expr = self.parse_or()
        if self.cur().kind == "OP" and self.cur().val == "?":
            self.advance()
            then_expr = self.parse_expr()
            self.expect("OP", ":")
            else_expr = self.parse_expr()
            return _TernaryExpr(expr, then_expr, else_expr)
        return expr

    def parse_or(self) -> Any:
        left = self.parse_and()
        while self.cur().kind == "OP" and self.cur().val == "||":
            op = self.advance().val
            left = _BinaryExpr(op, left, self.parse_and())
        return left

    def parse_and(self) -> Any:
        left = self.parse_equality()
        while self.cur().kind == "OP" and self.cur().val == "&&":
            op = self.advance().val
            left = _BinaryExpr(op, left, self.parse_equality())
        return left

    def parse_equality(self) -> Any:
        left = self.parse_relational()
        while self.cur().kind == "OP" and self.cur().val in ("==", "!="):
            op = self.advance().val
            left = _BinaryExpr(op, left, self.parse_relational())
        return left

    def parse_relational(self) -> Any:
        left = self.parse_additive()
        while self.cur().kind == "OP" and self.cur().val in ("<", "<=", ">", ">="):
            op = self.advance().val
            left = _BinaryExpr(op, left, self.parse_additive())
        return left

    def parse_additive(self) -> Any:
        left = self.parse_multiplicative()
        while self.cur().kind == "OP" and self.cur().val in ("+", "-"):
            op = self.advance().val
            left = _BinaryExpr(op, left, self.parse_multiplicative())
        return left

    def parse_multiplicative(self) -> Any:
        left = self.parse_power()
        while self.cur().kind == "OP" and self.cur().val in ("*", "/", "%"):
            op = self.advance().val
            left = _BinaryExpr(op, left, self.parse_power())
        return left

    def parse_power(self) -> Any:
        left = self.parse_unary()
        if self.cur().kind == "OP" and self.cur().val == "^":
            self.advance()
            return _BinaryExpr("^", left, self.parse_power())
        return left

    def parse_unary(self) -> Any:
        if self.cur().kind == "OP" and self.cur().val in ("-", "+", "!"):
            op = self.advance().val
            return _UnaryExpr(op, self.parse_unary())
        return self.parse_postfix()

    def parse_postfix(self) -> Any:
        expr = self.parse_primary()
        while True:
            if self.cur().kind == "[":
                self.advance()
                idx_expr = self.parse_expr()
                self.expect("]")
                expr = _IndexExpr(expr, idx_expr)
            elif self.cur().kind == "DOT":
                self.advance()
                attr = self.expect("IDENT").val
                expr = _AttrExpr(expr, attr)
            else:
                break
        return expr

    def parse_primary(self) -> Any:
        tok = self.cur()
        if tok.kind == "NUMBER":
            self.advance()
            return _LiteralExpr(tok.val)
        if tok.kind == "STRING":
            self.advance()
            return _LiteralExpr(tok.val)
        if tok.kind == "KW":
            if tok.val == "true":
                self.advance()
                return _LiteralExpr(True)
            if tok.val == "false":
                self.advance()
                return _LiteralExpr(False)
            if tok.val == "undef":
                self.advance()
                return _LiteralExpr(None)
            if tok.val == "let":
                self.advance()
                bindings = self.parse_bindings_parens()
                return _LetExpr(bindings, self.parse_expr())
        if tok.kind == "IDENT":
            name = self.advance().val
            if self.cur().kind == "(":
                pos_args, kw_args = self.parse_call_args()
                return _CallExpr(name, pos_args, kw_args)
            return _VarExpr(name)
        if tok.kind == "(":
            self.advance()
            inner = self.parse_expr()
            self.expect(")")
            return inner
        if tok.kind == "[":
            return self.parse_bracket_expr()
        raise ScadCompileError(f"Unexpected expression token {tok.kind}({tok.val!r}) at offset {tok.pos}")

    def parse_bracket_expr(self) -> Any:
        self.expect("[")
        if self.cur().kind == "]":
            self.advance()
            return _ListExpr([])
        # List comprehension: [for (x = ...) [if (...)] expr]
        if self.cur().kind == "KW" and self.cur().val == "for":
            self.advance()
            bindings = self.parse_bindings_parens()
            cond = None
            if self.cur().kind == "KW" and self.cur().val == "if":
                self.advance()
                self.expect("(")
                cond = self.parse_expr()
                self.expect(")")
            if self.cur().kind == "KW" and self.cur().val == "each":
                self.advance()
            body = self.parse_expr()
            self.expect("]")
            return _ListCompForExpr(bindings, cond, body)

        first = self.parse_expr()
        # Range literal: [start : end] or [start : step : end]
        if self.cur().kind == "OP" and self.cur().val == ":":
            self.advance()
            second = self.parse_expr()
            if self.cur().kind == "OP" and self.cur().val == ":":
                self.advance()
                third = self.parse_expr()
                self.expect("]")
                return _RangeExpr(first, second, third)
            self.expect("]")
            return _RangeExpr(first, None, second)

        items = [first]
        while self.cur().kind == ",":
            self.advance()
            if self.cur().kind == "]":
                break
            items.append(self.parse_expr())
        self.expect("]")
        return _ListExpr(items)


# ---------------------------------------------------------------------------
# Parameter Extraction (OpenSCAD & Python OCP)
# ---------------------------------------------------------------------------


def extract_scad_parameters(code: str) -> list[dict[str, Any]]:
    """Extract top-level scalar OpenSCAD parameters (excluding $-system vars, max 30)."""
    params_by_name: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    try:
        stmts = _ScadParser(_tokenize_scad(code)).parse_program()
        eval_ctx = _ScadEvalContext(vars={}, funcs={}, modules={})
        for stmt in stmts:
            if isinstance(stmt, _FunctionDefStmt):
                eval_ctx.funcs[stmt.name] = (stmt, eval_ctx)
        for stmt in stmts:
            if isinstance(stmt, _AssignStmt):
                try:
                    val = _eval_expr(stmt.expr, eval_ctx)
                except Exception:
                    continue
                eval_ctx.vars[stmt.name] = val
                if stmt.name.startswith("$"):
                    continue
                if isinstance(val, (bool, int, float, str)):
                    if stmt.name not in params_by_name:
                        if len(order) >= MAX_EXTRACTED_PARAMS:
                            continue
                        order.append(stmt.name)
                    params_by_name[stmt.name] = _param_entry(stmt.name, val)
        return [params_by_name[k] for k in order]
    except ScadCompileError:
        pass

    # Fallback top-level scanner for files using exotic OpenSCAD syntax
    cleaned = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    cleaned = re.sub(r"//[^\n]*", "", cleaned)
    depth = 0
    buf: list[str] = []
    for ch in cleaned:
        if ch in "{([":
            depth += 1
        elif ch in "})]":
            depth = max(0, depth - 1)
        elif depth == 0:
            buf.append(ch)
    top_text = "".join(buf)
    assign_re = re.compile(r"(?:^|;)\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;]+)")
    for m in assign_re.finditer(top_text):
        name = m.group(1)
        if name.startswith("$"):
            continue
        raw = m.group(2).strip()
        val: bool | int | float | str | None = None
        if raw == "true":
            val = True
        elif raw == "false":
            val = False
        elif len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            val = raw[1:-1]
        else:
            try:
                val = int(raw) if re.fullmatch(r"[-+]?\d+", raw) else float(raw)
            except ValueError:
                val = None
        if val is not None:
            if name not in params_by_name:
                if len(order) >= MAX_EXTRACTED_PARAMS:
                    continue
                order.append(name)
            params_by_name[name] = _param_entry(name, val)
    return [params_by_name[k] for k in order]


def _extract_ast_scalar_literal(node: ast.AST | None) -> tuple[bool, bool | int | float | str]:
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, bool):
            return True, v
        if isinstance(v, (int, float, str)):
            return True, v
        return False, 0
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        if isinstance(node.operand, ast.Constant):
            ov = node.operand.value
            if isinstance(ov, (int, float)) and not isinstance(ov, bool):
                return True, (-ov if isinstance(node.op, ast.USub) else +ov)
    return False, 0


def extract_pycad_parameters(code: str) -> list[dict[str, Any]]:
    """Extract top-level scalar constant assignments from Python CAD source (max 30)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    params_by_name: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for node in tree.body:
        target_name: str | None = None
        val_node: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            val_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target_name = node.target.id
            val_node = node.value

        if not target_name or target_name.startswith("_"):
            continue
        ok, val = _extract_ast_scalar_literal(val_node)
        if not ok:
            continue
        if target_name not in params_by_name:
            if len(order) >= MAX_EXTRACTED_PARAMS:
                continue
            order.append(target_name)
        params_by_name[target_name] = _param_entry(target_name, val)

    return [params_by_name[k] for k in order]


# ---------------------------------------------------------------------------
# OpenSCAD Expression & B-Rep CSG Evaluator
# ---------------------------------------------------------------------------


@dataclass
class _RangeValue:
    start: float
    step: float
    end: float

    def iter_values(self) -> list[int | float]:
        if abs(self.step) < 1e-12:
            raise ScadCompileError("Range step cannot be zero")
        out: list[int | float] = []
        cur = self.start
        eps = abs(self.step) * 1e-9 + 1e-12
        is_int_range = (
            float(self.start).is_integer()
            and float(self.step).is_integer()
            and float(self.end).is_integer()
        )
        while (self.step > 0 and cur <= self.end + eps) or (self.step < 0 and cur >= self.end - eps):
            if len(out) >= MAX_LOOP_ITERATIONS:
                raise ScadCompileError(f"Loop exceeded {MAX_LOOP_ITERATIONS} iterations")
            out.append(int(round(cur)) if is_int_range else cur)
            cur += self.step
        return out


@dataclass
class _ScadBudget:
    ops: int = 0
    max_ops: int = MAX_SCAD_OPS
    deadline: float = 0.0

    def tick(self, cost: int = 1) -> None:
        self.ops += cost
        if self.ops > self.max_ops:
            raise ScadCompileError(f"OpenSCAD evaluation exceeded global operation cap ({self.max_ops} ops)")
        if self.deadline > 0.0 and (self.ops & 63) == 0 and time.monotonic() > self.deadline:
            raise ScadCompileError("OpenSCAD evaluation timed out")


@dataclass
class _ScadEvalContext:
    vars: dict[str, Any]
    funcs: dict[str, tuple[_FunctionDefStmt, _ScadEvalContext]]
    modules: dict[str, tuple[_ModuleDefStmt, _ScadEvalContext]]
    children_nodes: list[Any] | None = None
    children_ctx: _ScadEvalContext | None = None
    budget: _ScadBudget = field(default_factory=_ScadBudget)

    def child_scope(self) -> _ScadEvalContext:
        return _ScadEvalContext(
            vars=dict(self.vars),
            funcs=dict(self.funcs),
            modules=dict(self.modules),
            children_nodes=self.children_nodes,
            children_ctx=self.children_ctx,
            budget=self.budget,
        )


def _is_truthy(val: Any) -> bool:
    if val is None or val is False:
        return False
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, (str, list)):
        return len(val) > 0
    return True


def _as_num(val: Any, label: str = "value") -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ScadCompileError(f"Expected numeric {label}, got {val!r}")
    return float(val)


def _eval_builtin_func(name: str, args: list[Any]) -> Any:
    if name == "sin":
        return math.sin(math.radians(_as_num(args[0], "sin arg")))
    if name == "cos":
        return math.cos(math.radians(_as_num(args[0], "cos arg")))
    if name == "tan":
        return math.tan(math.radians(_as_num(args[0], "tan arg")))
    if name == "asin":
        return math.degrees(math.asin(_as_num(args[0], "asin arg")))
    if name == "acos":
        return math.degrees(math.acos(_as_num(args[0], "acos arg")))
    if name == "atan":
        return math.degrees(math.atan(_as_num(args[0], "atan arg")))
    if name == "atan2":
        return math.degrees(math.atan2(_as_num(args[0], "atan2 y"), _as_num(args[1], "atan2 x")))
    if name == "sqrt":
        return math.sqrt(_as_num(args[0], "sqrt arg"))
    if name == "abs":
        v = args[0]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ScadCompileError(f"abs() expects number, got {v!r}")
        return abs(v)
    if name == "min":
        seq = args[0] if (len(args) == 1 and isinstance(args[0], list)) else args
        return min(_as_num(x, "min item") if isinstance(x, bool) else x for x in seq)
    if name == "max":
        seq = args[0] if (len(args) == 1 and isinstance(args[0], list)) else args
        return max(_as_num(x, "max item") if isinstance(x, bool) else x for x in seq)
    if name == "pow":
        return math.pow(_as_num(args[0], "pow base"), _as_num(args[1], "pow exp"))
    if name == "floor":
        return math.floor(_as_num(args[0], "floor arg"))
    if name == "ceil":
        return math.ceil(_as_num(args[0], "ceil arg"))
    if name == "round":
        return round(_as_num(args[0], "round arg"))
    if name == "len":
        if not isinstance(args[0], (list, str)):
            raise ScadCompileError(f"len() expects list or string, got {args[0]!r}")
        return len(args[0])
    if name == "norm":
        if not isinstance(args[0], list):
            raise ScadCompileError("norm() expects vector list")
        return math.sqrt(sum(_as_num(x) ** 2 for x in args[0]))
    if name == "sign":
        v = _as_num(args[0], "sign arg")
        return 1 if v > 0 else (-1 if v < 0 else 0)
    if name == "exp":
        return math.exp(_as_num(args[0], "exp arg"))
    if name == "ln":
        return math.log(_as_num(args[0], "ln arg"))
    if name == "log":
        return math.log10(_as_num(args[0], "log arg"))
    if name == "str":
        return "".join("" if a is None else ("true" if a is True else "false" if a is False else str(a)) for a in args)
    if name == "concat":
        out: list[Any] = []
        for a in args:
            if isinstance(a, list):
                out.extend(a)
            else:
                out.append(a)
        return out
    raise ScadCompileError(f"Unknown OpenSCAD function '{name}()'")


def _bind_callable_params(
    param_defs: list[tuple[str, Any | None]],
    pos_vals: list[Any],
    kw_vals: dict[str, Any],
    def_ctx: _ScadEvalContext,
) -> _ScadEvalContext:
    call_ctx = def_ctx.child_scope()
    for k, v in kw_vals.items():
        if k.startswith("$"):
            call_ctx.vars[k] = v
    for idx, (pname, default_expr) in enumerate(param_defs):
        if pname in kw_vals:
            call_ctx.vars[pname] = kw_vals[pname]
        elif idx < len(pos_vals):
            call_ctx.vars[pname] = pos_vals[idx]
        elif default_expr is not None:
            call_ctx.vars[pname] = _eval_expr(default_expr, call_ctx)
        else:
            call_ctx.vars[pname] = None
    return call_ctx


def _iter_loop_domain(domain: Any) -> list[Any]:
    if isinstance(domain, _RangeValue):
        return domain.iter_values()
    if isinstance(domain, list):
        if len(domain) > MAX_LOOP_ITERATIONS:
            raise ScadCompileError(f"Loop list exceeded {MAX_LOOP_ITERATIONS} elements")
        return domain
    raise ScadCompileError(f"Cannot iterate over {domain!r} in for-loop")


def _eval_list_comp(
    bindings: list[tuple[str, Any]],
    b_idx: int,
    cond: Any | None,
    body: Any,
    ctx: _ScadEvalContext,
    acc: list[Any],
) -> None:
    ctx.budget.tick()
    if b_idx >= len(bindings):
        if cond is None or _is_truthy(_eval_expr(cond, ctx)):
            acc.append(_eval_expr(body, ctx))
        return
    var_name, dom_expr = bindings[b_idx]
    items = _iter_loop_domain(_eval_expr(dom_expr, ctx))
    for val in items:
        ctx.budget.tick()
        if len(acc) >= MAX_LOOP_ITERATIONS:
            raise ScadCompileError(f"List comprehension exceeded {MAX_LOOP_ITERATIONS} items")
        sub = ctx.child_scope()
        sub.vars[var_name] = val
        _eval_list_comp(bindings, b_idx + 1, cond, body, sub, acc)


def _eval_expr(node: Any, ctx: _ScadEvalContext) -> Any:
    ctx.budget.tick()
    if isinstance(node, _LiteralExpr):
        return node.value
    if isinstance(node, _VarExpr):
        if node.name == "PI":
            return math.pi
        if node.name not in ctx.vars:
            raise ScadCompileError(f"Undefined variable '{node.name}'")
        return ctx.vars[node.name]
    if isinstance(node, _ListExpr):
        return [_eval_expr(it, ctx) for it in node.items]
    if isinstance(node, _ListCompForExpr):
        acc: list[Any] = []
        _eval_list_comp(node.bindings, 0, node.cond, node.body, ctx, acc)
        return acc
    if isinstance(node, _RangeExpr):
        start = _as_num(_eval_expr(node.start, ctx), "range start")
        end = _as_num(_eval_expr(node.end, ctx), "range end")
        if node.step is not None:
            step = _as_num(_eval_expr(node.step, ctx), "range step")
        else:
            step = 1.0 if start <= end else -1.0
        return _RangeValue(start=start, step=step, end=end)
    if isinstance(node, _IndexExpr):
        target = _eval_expr(node.target, ctx)
        idx = _eval_expr(node.index, ctx)
        if not isinstance(target, (list, str)) or isinstance(idx, bool) or not isinstance(idx, (int, float)):
            raise ScadCompileError(f"Invalid indexing {target!r}[{idx!r}]")
        i = int(idx)
        if i < 0 or i >= len(target):
            raise ScadCompileError(f"Index {i} out of bounds for length {len(target)}")
        return target[i]
    if isinstance(node, _AttrExpr):
        target = _eval_expr(node.target, ctx)
        axis_map = {"x": 0, "y": 1, "z": 2}
        if isinstance(target, list) and node.attr in axis_map:
            pos = axis_map[node.attr]
            if pos < len(target):
                return target[pos]
        raise ScadCompileError(f"Invalid attribute '.{node.attr}' on {target!r}")
    if isinstance(node, _UnaryExpr):
        val = _eval_expr(node.operand, ctx)
        if node.op == "!":
            return not _is_truthy(val)
        if node.op == "-":
            if isinstance(val, list):
                return [-_as_num(x) for x in val]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ScadCompileError(f"Unary '-' requires number or vector, got {val!r}")
            return -val
        if node.op == "+":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ScadCompileError(f"Unary '+' requires number, got {val!r}")
            return +val
    if isinstance(node, _TernaryExpr):
        return _eval_expr(node.then_expr, ctx) if _is_truthy(_eval_expr(node.cond, ctx)) else _eval_expr(node.else_expr, ctx)
    if isinstance(node, _LetExpr):
        sub = ctx.child_scope()
        for k, vexpr in node.bindings:
            sub.vars[k] = _eval_expr(vexpr, sub)
        return _eval_expr(node.body, sub)
    if isinstance(node, _BinaryExpr):
        op = node.op
        if op == "&&":
            return _is_truthy(_eval_expr(node.left, ctx)) and _is_truthy(_eval_expr(node.right, ctx))
        if op == "||":
            return _is_truthy(_eval_expr(node.left, ctx)) or _is_truthy(_eval_expr(node.right, ctx))
        lv = _eval_expr(node.left, ctx)
        rv = _eval_expr(node.right, ctx)
        if op == "==":
            return lv == rv and type(lv) is type(rv) if isinstance(lv, bool) or isinstance(rv, bool) else lv == rv
        if op == "!=":
            return not (lv == rv and type(lv) is type(rv) if isinstance(lv, bool) or isinstance(rv, bool) else lv == rv)
        if op in ("<", "<=", ">", ">="):
            ln = _as_num(lv, op)
            rn = _as_num(rv, op)
            if op == "<":
                return ln < rn
            if op == "<=":
                return ln <= rn
            if op == ">":
                return ln > rn
            return ln >= rn
        if op == "+":
            if isinstance(lv, list) and isinstance(rv, list) and len(lv) == len(rv):
                return [_as_num(a) + _as_num(b) for a, b in zip(lv, rv)]
            if isinstance(lv, str) and isinstance(rv, str):
                return lv + rv
            if not isinstance(lv, bool) and not isinstance(rv, bool) and isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
                return lv + rv
            raise ScadCompileError(f"Cannot add {lv!r} and {rv!r}")
        if op == "-":
            if isinstance(lv, list) and isinstance(rv, list) and len(lv) == len(rv):
                return [_as_num(a) - _as_num(b) for a, b in zip(lv, rv)]
            if not isinstance(lv, bool) and not isinstance(rv, bool) and isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
                return lv - rv
            raise ScadCompileError(f"Cannot subtract {rv!r} from {lv!r}")
        if op == "*":
            if isinstance(lv, list) and not isinstance(rv, bool) and isinstance(rv, (int, float)):
                return [_as_num(a) * rv for a in lv]
            if isinstance(rv, list) and not isinstance(lv, bool) and isinstance(lv, (int, float)):
                return [lv * _as_num(b) for b in rv]
            if isinstance(lv, list) and isinstance(rv, list) and len(lv) == len(rv):
                return sum(_as_num(a) * _as_num(b) for a, b in zip(lv, rv))
            if not isinstance(lv, bool) and not isinstance(rv, bool) and isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
                return lv * rv
            raise ScadCompileError(f"Cannot multiply {lv!r} and {rv!r}")
        if op == "/":
            if isinstance(lv, list) and not isinstance(rv, bool) and isinstance(rv, (int, float)):
                return [_as_num(a) / float(rv) for a in lv]
            rn = _as_num(rv, "divisor")
            if abs(rn) < 1e-15:
                raise ScadCompileError("Division by zero in OpenSCAD expression")
            return _as_num(lv, "dividend") / rn
        if op == "%":
            rn = _as_num(rv, "modulo divisor")
            if abs(rn) < 1e-15:
                raise ScadCompileError("Modulo by zero in OpenSCAD expression")
            return math.fmod(_as_num(lv, "modulo dividend"), rn)
        if op == "^":
            return math.pow(_as_num(lv, "power base"), _as_num(rv, "power exponent"))
    if isinstance(node, _CallExpr):
        pos_vals = [_eval_expr(a, ctx) for a in node.pos_args]
        kw_vals = {k: _eval_expr(v, ctx) for k, v in node.kw_args}
        if node.name in ctx.funcs:
            fdef, fctx = ctx.funcs[node.name]
            call_ctx = _bind_callable_params(fdef.params, pos_vals, kw_vals, fctx)
            return _eval_expr(fdef.expr, call_ctx)
        if kw_vals:
            raise ScadCompileError(f"Builtin function '{node.name}()' does not accept keyword arguments")
        return _eval_builtin_func(node.name, pos_vals)

    raise ScadCompileError(f"Unsupported expression AST node: {type(node).__name__}")


# ---------------------------------------------------------------------------
# OpenCASCADE B-Rep Primitives, Transforms & Booleans
# ---------------------------------------------------------------------------


def _fuse_ocp_shapes(shapes: list[Any]) -> Any | None:
    from OCP.BRep import BRep_Builder
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.TopoDS import TopoDS_Compound

    valid = [s for s in shapes if s is not None and not s.IsNull()]
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]

    acc = valid[0]
    for nxt in valid[1:]:
        op = BRepAlgoAPI_Fuse(acc, nxt)
        if op.IsDone() and not op.Shape().IsNull():
            acc = op.Shape()
        else:
            comp = TopoDS_Compound()
            builder = BRep_Builder()
            builder.MakeCompound(comp)
            builder.Add(comp, acc)
            builder.Add(comp, nxt)
            acc = comp
    return acc


def _cut_ocp_shapes(base: Any, tools: list[Any]) -> Any | None:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    if base is None or base.IsNull():
        return None
    acc = base
    for tool in tools:
        if tool is None or tool.IsNull():
            continue
        op = BRepAlgoAPI_Cut(acc, tool)
        if not op.IsDone():
            raise ScadCompileError("OpenCASCADE boolean difference (BRepAlgoAPI_Cut) failed")
        acc = op.Shape()
        if acc.IsNull():
            return None
    return acc


def _intersect_ocp_shapes(shapes: list[Any]) -> Any | None:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    valid = [s for s in shapes if s is not None and not s.IsNull()]
    if not valid:
        return None
    acc = valid[0]
    for nxt in valid[1:]:
        op = BRepAlgoAPI_Common(acc, nxt)
        if not op.IsDone():
            raise ScadCompileError("OpenCASCADE boolean intersection (BRepAlgoAPI_Common) failed")
        acc = op.Shape()
        if acc.IsNull():
            return None
    return acc


def _build_polygon_face(pts_2d: list[tuple[float, float]]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.gp import gp_Pnt

    cleaned: list[tuple[float, float]] = []
    for x, y in pts_2d:
        if not cleaned or math.hypot(x - cleaned[-1][0], y - cleaned[-1][1]) > 1e-9:
            cleaned.append((x, y))
    if len(cleaned) >= 2 and math.hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= 1e-9:
        cleaned.pop()
    if len(cleaned) < 3:
        raise ScadCompileError("polygon() requires at least 3 distinct points")

    wire_maker = BRepBuilderAPI_MakeWire()
    gp_pts = [gp_Pnt(x, y, 0.0) for x, y in cleaned]
    for idx in range(len(gp_pts)):
        edge = BRepBuilderAPI_MakeEdge(gp_pts[idx], gp_pts[(idx + 1) % len(gp_pts)]).Edge()
        wire_maker.Add(edge)
    return BRepBuilderAPI_MakeFace(wire_maker.Wire()).Face()


def _make_cube(pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    size = kw.get("size", pos[0] if len(pos) >= 1 else 1.0)
    center_raw = kw.get("center", pos[1] if len(pos) >= 2 else False)
    center = _is_truthy(center_raw)

    if isinstance(size, list):
        if len(size) != 3:
            raise ScadCompileError(f"cube() size vector must have 3 elements, got {size!r}")
        dx, dy, dz = _as_num(size[0], "cube x"), _as_num(size[1], "cube y"), _as_num(size[2], "cube z")
    else:
        s = _as_num(size, "cube size")
        dx = dy = dz = s

    if dx <= 0 or dy <= 0 or dz <= 0:
        raise ScadCompileError(f"cube() dimensions must be > 0, got [{dx}, {dy}, {dz}]")

    origin = gp_Pnt(-dx / 2.0, -dy / 2.0, -dz / 2.0) if center else gp_Pnt(0.0, 0.0, 0.0)
    return BRepPrimAPI_MakeBox(origin, dx, dy, dz).Shape()


def _make_sphere(pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeSphere
    from OCP.gp import gp_Pnt

    if "d" in kw and kw["d"] is not None:
        r = _as_num(kw["d"], "sphere d") / 2.0
    elif "r" in kw and kw["r"] is not None:
        r = _as_num(kw["r"], "sphere r")
    elif len(pos) >= 1:
        r = _as_num(pos[0], "sphere r")
    else:
        r = 1.0
    if r <= 0:
        raise ScadCompileError(f"sphere() radius must be > 0, got {r}")
    return BRepPrimAPI_MakeSphere(gp_Pnt(0.0, 0.0, 0.0), r).Shape()


def _make_cylinder(pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    h = _as_num(kw.get("h", pos[0] if len(pos) >= 1 else 1.0), "cylinder h")
    center = _is_truthy(kw.get("center", pos[3] if len(pos) >= 4 else False))

    pos_r1 = pos[1] if len(pos) >= 2 else None
    pos_r2 = pos[2] if len(pos) >= 3 else (pos[1] if len(pos) == 2 else None)

    base_r = None
    if "d" in kw and kw["d"] is not None:
        base_r = _as_num(kw["d"], "cylinder d") / 2.0
    elif "r" in kw and kw["r"] is not None:
        base_r = _as_num(kw["r"], "cylinder r")

    if "d1" in kw and kw["d1"] is not None:
        r1 = _as_num(kw["d1"], "cylinder d1") / 2.0
    elif "r1" in kw and kw["r1"] is not None:
        r1 = _as_num(kw["r1"], "cylinder r1")
    elif pos_r1 is not None:
        r1 = _as_num(pos_r1, "cylinder r1")
    elif base_r is not None:
        r1 = base_r
    else:
        r1 = 1.0

    if "d2" in kw and kw["d2"] is not None:
        r2 = _as_num(kw["d2"], "cylinder d2") / 2.0
    elif "r2" in kw and kw["r2"] is not None:
        r2 = _as_num(kw["r2"], "cylinder r2")
    elif pos_r2 is not None:
        r2 = _as_num(pos_r2, "cylinder r2")
    elif base_r is not None:
        r2 = base_r
    else:
        r2 = 1.0

    if h <= 0 or r1 < 0 or r2 < 0 or (r1 <= 1e-12 and r2 <= 1e-12):
        raise ScadCompileError(f"Invalid cylinder() dimensions h={h}, r1={r1}, r2={r2}")

    z0 = -h / 2.0 if center else 0.0
    ax = gp_Ax2(gp_Pnt(0.0, 0.0, z0), gp_Dir(0.0, 0.0, 1.0))
    if abs(r1 - r2) <= 1e-9:
        return BRepPrimAPI_MakeCylinder(ax, r1, h).Shape()
    return BRepPrimAPI_MakeCone(ax, r1, r2, h).Shape()


def _make_circle_2d(pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

    if "d" in kw and kw["d"] is not None:
        r = _as_num(kw["d"], "circle d") / 2.0
    elif "r" in kw and kw["r"] is not None:
        r = _as_num(kw["r"], "circle r")
    elif len(pos) >= 1:
        r = _as_num(pos[0], "circle r")
    else:
        r = 1.0
    if r <= 0:
        raise ScadCompileError(f"circle() radius must be > 0, got {r}")

    circ = gp_Circ(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), r)
    wire = BRepBuilderAPI_MakeWire(BRepBuilderAPI_MakeEdge(circ).Edge()).Wire()
    return BRepBuilderAPI_MakeFace(wire).Face()


def _make_square_2d(pos: list[Any], kw: dict[str, Any]) -> Any:
    size = kw.get("size", pos[0] if len(pos) >= 1 else 1.0)
    center = _is_truthy(kw.get("center", pos[1] if len(pos) >= 2 else False))
    if isinstance(size, list):
        if len(size) < 2:
            raise ScadCompileError(f"square() size vector must have 2 elements, got {size!r}")
        sx, sy = _as_num(size[0], "square x"), _as_num(size[1], "square y")
    else:
        sx = sy = _as_num(size, "square size")
    if sx <= 0 or sy <= 0:
        raise ScadCompileError(f"square() dimensions must be > 0, got [{sx}, {sy}]")
    x0 = -sx / 2.0 if center else 0.0
    y0 = -sy / 2.0 if center else 0.0
    return _build_polygon_face([(x0, y0), (x0 + sx, y0), (x0 + sx, y0 + sy), (x0, y0 + sy)])


def _make_polygon_2d(pos: list[Any], kw: dict[str, Any]) -> Any:
    pts_raw = kw.get("points", pos[0] if len(pos) >= 1 else None)
    paths_raw = kw.get("paths", pos[1] if len(pos) >= 2 else None)
    if not isinstance(pts_raw, list) or len(pts_raw) < 3:
        raise ScadCompileError("polygon() requires a points=[[x,y], ...] list with >= 3 vertices")
    pts = [(_as_num(p[0], "polygon x"), _as_num(p[1], "polygon y")) for p in pts_raw]

    if isinstance(paths_raw, list) and paths_raw:
        outer_idx = [int(_as_num(i, "path idx")) for i in paths_raw[0]]
        outer_face = _build_polygon_face([pts[i] for i in outer_idx])
        hole_faces = [
            _build_polygon_face([pts[int(_as_num(i, "hole idx"))] for i in hpath])
            for hpath in paths_raw[1:]
            if isinstance(hpath, list) and len(hpath) >= 3
        ]
        return _cut_ocp_shapes(outer_face, hole_faces) if hole_faces else outer_face

    return _build_polygon_face(pts)


def _apply_translate(shape: Any, pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Trsf, gp_Vec

    v = kw.get("v", pos[0] if len(pos) >= 1 else [0.0, 0.0, 0.0])
    if not isinstance(v, list) or len(v) < 2:
        raise ScadCompileError(f"translate() expects [x, y, z] vector, got {v!r}")
    dx = _as_num(v[0], "translate x")
    dy = _as_num(v[1], "translate y")
    dz = _as_num(v[2], "translate z") if len(v) >= 3 else 0.0
    if abs(dx) <= 1e-15 and abs(dy) <= 1e-15 and abs(dz) <= 1e-15:
        return shape
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(dx, dy, dz))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def _apply_rotate(shape: Any, pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf

    a = kw.get("a", pos[0] if len(pos) >= 1 else 0.0)
    v = kw.get("v", pos[1] if len(pos) >= 2 else None)

    if isinstance(a, list):
        rx = _as_num(a[0], "rotate rx") if len(a) >= 1 else 0.0
        ry = _as_num(a[1], "rotate ry") if len(a) >= 2 else 0.0
        rz = _as_num(a[2], "rotate rz") if len(a) >= 3 else 0.0
        cur = shape
        for deg, axis_dir in ((rx, (1.0, 0.0, 0.0)), (ry, (0.0, 1.0, 0.0)), (rz, (0.0, 0.0, 1.0))):
            if abs(deg) > 1e-12:
                trsf = gp_Trsf()
                trsf.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(*axis_dir)), math.radians(deg))
                cur = BRepBuilderAPI_Transform(cur, trsf, True).Shape()
        return cur

    deg = _as_num(a, "rotate angle")
    if abs(deg) <= 1e-12:
        return shape
    if v is not None:
        if not isinstance(v, list) or len(v) < 3:
            raise ScadCompileError(f"rotate() axis v must be [vx, vy, vz], got {v!r}")
        vx, vy, vz = _as_num(v[0], "vx"), _as_num(v[1], "vy"), _as_num(v[2], "vz")
    else:
        vx, vy, vz = 0.0, 0.0, 1.0
    if math.sqrt(vx * vx + vy * vy + vz * vz) <= 1e-12:
        raise ScadCompileError("rotate() axis vector cannot be zero")
    trsf = gp_Trsf()
    trsf.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(vx, vy, vz)), math.radians(deg))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def _apply_scale(shape: Any, pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_GTransform, BRepBuilderAPI_Transform
    from OCP.gp import gp_GTrsf, gp_Mat, gp_Pnt, gp_Trsf

    v = kw.get("v", pos[0] if len(pos) >= 1 else 1.0)
    if isinstance(v, list):
        if len(v) < 2:
            raise ScadCompileError(f"scale() vector requires at least 2 elements, got {v!r}")
        sx = _as_num(v[0], "scale x")
        sy = _as_num(v[1], "scale y")
        sz = _as_num(v[2], "scale z") if len(v) >= 3 else 1.0
    else:
        sx = sy = sz = _as_num(v, "scale factor")

    if abs(sx) <= 1e-12 or abs(sy) <= 1e-12 or abs(sz) <= 1e-12:
        raise ScadCompileError(f"scale() factors must be non-zero, got [{sx}, {sy}, {sz}]")
    if abs(sx - 1.0) <= 1e-12 and abs(sy - 1.0) <= 1e-12 and abs(sz - 1.0) <= 1e-12:
        return shape
    if sx > 0 and abs(sx - sy) <= 1e-12 and abs(sy - sz) <= 1e-12:
        trsf = gp_Trsf()
        trsf.SetScale(gp_Pnt(0.0, 0.0, 0.0), sx)
        return BRepBuilderAPI_Transform(shape, trsf, True).Shape()

    gt = gp_GTrsf()
    gt.SetVectorialPart(gp_Mat(sx, 0.0, 0.0, 0.0, sy, 0.0, 0.0, 0.0, sz))
    return BRepBuilderAPI_GTransform(shape, gt, True).Shape()


def _apply_mirror(shape: Any, pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

    v = kw.get("v", pos[0] if len(pos) >= 1 else [1.0, 0.0, 0.0])
    if not isinstance(v, list) or len(v) < 2:
        raise ScadCompileError(f"mirror() expects normal vector [nx, ny, nz], got {v!r}")
    nx = _as_num(v[0], "mirror nx")
    ny = _as_num(v[1], "mirror ny")
    nz = _as_num(v[2], "mirror nz") if len(v) >= 3 else 0.0
    if math.sqrt(nx * nx + ny * ny + nz * nz) <= 1e-12:
        return shape
    trsf = gp_Trsf()
    trsf.SetMirror(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(nx, ny, nz)))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def _apply_linear_extrude(profile: Any, pos: list[Any], kw: dict[str, Any]) -> Any:
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Trsf, gp_Vec

    h_raw = kw.get("height", kw.get("h", pos[0] if len(pos) >= 1 else 100.0))
    height = _as_num(h_raw, "linear_extrude height")
    if height <= 0:
        raise ScadCompileError(f"linear_extrude() height must be > 0, got {height}")
    center = _is_truthy(kw.get("center", False))

    base = profile
    if center:
        trsf = gp_Trsf()
        trsf.SetTranslation(gp_Vec(0.0, 0.0, -height / 2.0))
        base = BRepBuilderAPI_Transform(base, trsf, True).Shape()
    return BRepPrimAPI_MakePrism(base, gp_Vec(0.0, 0.0, height)).Shape()


# ---------------------------------------------------------------------------
# Statement Execution & CSG Tree Evaluation
# ---------------------------------------------------------------------------


def _is_non_geometric_stmt(stmt: Any) -> bool:
    return isinstance(stmt, (_EmptyStmt, _DisabledStmt, _AssignStmt, _ModuleDefStmt, _FunctionDefStmt))


def _hoist_declarations(stmts: list[Any], ctx: _ScadEvalContext) -> None:
    for s in stmts:
        if isinstance(s, _FunctionDefStmt):
            ctx.funcs[s.name] = (s, ctx)
        elif isinstance(s, _ModuleDefStmt):
            ctx.modules[s.name] = (s, ctx)


def _eval_child_slots(
    child_node: Any | None,
    ctx: _ScadEvalContext,
    top_overrides: dict[str, Any] | None = None,
) -> list[tuple[bool, Any | None]]:
    """Evaluate a child statement or block into (is_geometric_slot, shape) items."""
    if child_node is None:
        return []
    if isinstance(child_node, _BlockStmt):
        sub = ctx.child_scope()
        _hoist_declarations(child_node.stmts, sub)
        slots: list[tuple[bool, Any | None]] = []
        for s in child_node.stmts:
            if _is_non_geometric_stmt(s):
                _eval_stmt(s, sub, top_overrides=top_overrides)
            else:
                slots.append((True, _eval_stmt(s, sub, top_overrides=None)))
        return slots
    if _is_non_geometric_stmt(child_node):
        _eval_stmt(child_node, ctx, top_overrides=top_overrides)
        return []
    return [(True, _eval_stmt(child_node, ctx, top_overrides=None))]


def _eval_for_bindings(
    bindings: list[tuple[str, Any]],
    b_idx: int,
    body: Any,
    ctx: _ScadEvalContext,
    shapes_out: list[Any],
) -> None:
    ctx.budget.tick()
    if b_idx >= len(bindings):
        s = _eval_stmt(body, ctx.child_scope(), top_overrides=None)
        if s is not None and not s.IsNull():
            shapes_out.append(s)
        return
    var_name, dom_expr = bindings[b_idx]
    items = _iter_loop_domain(_eval_expr(dom_expr, ctx))
    for val in items:
        ctx.budget.tick()
        if len(shapes_out) >= MAX_LOOP_ITERATIONS:
            raise ScadCompileError(f"for-loop geometry count exceeded {MAX_LOOP_ITERATIONS}")
        sub = ctx.child_scope()
        sub.vars[var_name] = val
        _eval_for_bindings(bindings, b_idx + 1, body, sub, shapes_out)


def _eval_stmt(
    stmt: Any,
    ctx: _ScadEvalContext,
    top_overrides: dict[str, Any] | None = None,
) -> Any | None:
    ctx.budget.tick()
    if isinstance(stmt, (_EmptyStmt, _DisabledStmt)):
        return None

    if isinstance(stmt, _AssignStmt):
        default_val = _eval_expr(stmt.expr, ctx)
        if top_overrides and stmt.name in top_overrides and top_overrides[stmt.name] is not None:
            ctx.vars[stmt.name] = _coerce_override(top_overrides[stmt.name], default_val)
        else:
            ctx.vars[stmt.name] = default_val
        return None

    if isinstance(stmt, _FunctionDefStmt):
        ctx.funcs[stmt.name] = (stmt, ctx)
        return None

    if isinstance(stmt, _ModuleDefStmt):
        ctx.modules[stmt.name] = (stmt, ctx)
        return None

    if isinstance(stmt, _BlockStmt):
        slots = _eval_child_slots(stmt, ctx, top_overrides=top_overrides)
        return _fuse_ocp_shapes([s for _, s in slots if s is not None])

    if isinstance(stmt, _IfStmt):
        if _is_truthy(_eval_expr(stmt.cond, ctx)):
            return _eval_stmt(stmt.then_branch, ctx.child_scope())
        if stmt.else_branch is not None:
            return _eval_stmt(stmt.else_branch, ctx.child_scope())
        return None

    if isinstance(stmt, _ForStmt):
        shapes: list[Any] = []
        _eval_for_bindings(stmt.bindings, 0, stmt.body, ctx, shapes)
        return _intersect_ocp_shapes(shapes) if stmt.intersect else _fuse_ocp_shapes(shapes)

    if isinstance(stmt, _LetStmt):
        sub = ctx.child_scope()
        for k, vexpr in stmt.bindings:
            sub.vars[k] = _eval_expr(vexpr, sub)
        return _eval_stmt(stmt.body, sub)

    if isinstance(stmt, _ModuleCallStmt):
        pos_vals = [_eval_expr(a, ctx) for a in stmt.pos_args]
        kw_vals = {k: _eval_expr(v, ctx) for k, v in stmt.kw_args}
        name = stmt.name

        # Leaf 3D & 2D primitives
        if name == "cube":
            return _make_cube(pos_vals, kw_vals)
        if name == "sphere":
            return _make_sphere(pos_vals, kw_vals)
        if name == "cylinder":
            return _make_cylinder(pos_vals, kw_vals)
        if name == "circle":
            return _make_circle_2d(pos_vals, kw_vals)
        if name == "square":
            return _make_square_2d(pos_vals, kw_vals)
        if name == "polygon":
            return _make_polygon_2d(pos_vals, kw_vals)
        if name == "echo":
            if stmt.child is not None:
                return _eval_stmt(stmt.child, ctx.child_scope())
            return None

        # children() inside user modules
        if name == "children":
            if not ctx.children_nodes or ctx.children_ctx is None:
                return None
            if pos_vals:
                idx_arg = pos_vals[0]
                indices = (
                    _iter_loop_domain(idx_arg)
                    if isinstance(idx_arg, (_RangeValue, list))
                    else [int(_as_num(idx_arg, "children index"))]
                )
                picked: list[Any] = []
                for idx in indices:
                    ii = int(idx)
                    if 0 <= ii < len(ctx.children_nodes):
                        picked.append(_eval_stmt(ctx.children_nodes[ii], ctx.children_ctx.child_scope()))
                return _fuse_ocp_shapes(picked)
            evaluated = [_eval_stmt(cn, ctx.children_ctx.child_scope()) for cn in ctx.children_nodes]
            return _fuse_ocp_shapes(evaluated)

        # User-defined module call (check before builtins or after? OpenSCAD allows user modules; check user modules if not core CSG)
        if name in ctx.modules:
            mdef, mctx = ctx.modules[name]
            call_ctx = _bind_callable_params(mdef.params, pos_vals, kw_vals, mctx)
            if stmt.child is None:
                child_list: list[Any] = []
            elif isinstance(stmt.child, _BlockStmt):
                child_list = [s for s in stmt.child.stmts if not _is_non_geometric_stmt(s)]
            else:
                child_list = [stmt.child]
            call_ctx.children_nodes = child_list
            call_ctx.children_ctx = ctx
            call_ctx.vars["$children"] = len(child_list)
            return _eval_stmt(mdef.body, call_ctx)

        # Boolean operations
        if name == "union":
            slots = _eval_child_slots(stmt.child, ctx)
            return _fuse_ocp_shapes([s for _, s in slots if s is not None])
        if name == "difference":
            slots = _eval_child_slots(stmt.child, ctx)
            if not slots:
                return None
            base = slots[0][1]
            if base is None or base.IsNull():
                return None
            return _cut_ocp_shapes(base, [s for _, s in slots[1:] if s is not None])
        if name == "intersection":
            slots = _eval_child_slots(stmt.child, ctx)
            geom = [s for _, s in slots if s is not None]
            return _intersect_ocp_shapes(geom)

        # Extrusions & Transforms
        slots = _eval_child_slots(stmt.child, ctx)
        combined = _fuse_ocp_shapes([s for _, s in slots if s is not None])
        if combined is None or combined.IsNull():
            if name in ("translate", "rotate", "scale", "mirror", "color", "linear_extrude"):
                return None
            raise ScadCompileError(f"Unknown OpenSCAD module '{name}()'")

        if name == "linear_extrude":
            return _apply_linear_extrude(combined, pos_vals, kw_vals)
        if name == "translate":
            return _apply_translate(combined, pos_vals, kw_vals)
        if name == "rotate":
            return _apply_rotate(combined, pos_vals, kw_vals)
        if name == "scale":
            return _apply_scale(combined, pos_vals, kw_vals)
        if name == "mirror":
            return _apply_mirror(combined, pos_vals, kw_vals)
        if name == "color":
            return combined

        raise ScadCompileError(f"Unsupported OpenSCAD module '{name}()'")

    raise ScadCompileError(f"Unsupported statement AST node: {type(stmt).__name__}")


def compile_scad_to_ocp_shape(
    code: str,
    overrides: dict[str, Any] | None = None,
    *,
    max_ops: int = MAX_SCAD_OPS,
    timeout_sec: float = DEFAULT_SCAD_TIMEOUT_SEC,
) -> Any:
    """Compile parametric OpenSCAD CSG source directly into an OpenCASCADE TopoDS_Shape."""
    stmts = _ScadParser(_tokenize_scad(code)).parse_program()
    deadline = time.monotonic() + max(0.05, float(timeout_sec)) if timeout_sec > 0 else 0.0
    ctx = _ScadEvalContext(
        vars={},
        funcs={},
        modules={},
        budget=_ScadBudget(max_ops=max(1, int(max_ops)), deadline=deadline),
    )
    if overrides:
        for k, v in overrides.items():
            if v is not None:
                ctx.vars[k] = v

    _hoist_declarations(stmts, ctx)
    top_shapes: list[Any] = []
    for stmt in stmts:
        res = _eval_stmt(stmt, ctx, top_overrides=overrides)
        if res is not None and not res.IsNull():
            top_shapes.append(res)

    final_shape = _fuse_ocp_shapes(top_shapes)
    if final_shape is None or final_shape.IsNull():
        raise ScadCompileError("OpenSCAD script produced no solid or surface geometry")
    return final_shape


# ---------------------------------------------------------------------------
# Subprocess Python OCP (.pycad / *.cad.py / *.ocp.py) Runner & Unified Evaluator
# ---------------------------------------------------------------------------


_PYCAD_SUBPROCESS_RUNNER = r"""
import ast
import json
import sys
from pathlib import Path

from OCP.BRepTools import BRepTools
from OCP.TopoDS import TopoDS_Shape

script_path = Path(sys.argv[1]).resolve()
overrides = json.loads(sys.argv[2])
out_brep = sys.argv[3]

source = script_path.read_text(encoding="utf-8", errors="ignore")
tree = ast.parse(source, filename=str(script_path))


def _extract_lit(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (bool, int, float, str)):
        return True, node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    ):
        v = node.operand.value
        return True, (-v if isinstance(node.op, ast.USub) else +v)
    return False, None


def _coerce(raw, default):
    if isinstance(default, bool):
        if isinstance(raw, str):
            return raw.strip().lower() in ("true", "1", "yes", "on")
        return bool(raw)
    if isinstance(default, (int, float)):
        f = float(raw)
        if isinstance(default, int) and f.is_integer():
            return int(f)
        return f
    if isinstance(default, str):
        return str(raw)
    return raw


class _TopLevelParamTransformer(ast.NodeTransformer):
    def visit_Module(self, node):
        new_body = []
        for stmt in node.body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                name = stmt.targets[0].id
                if not name.startswith("_") and name in overrides and overrides[name] is not None:
                    ok, cur_val = _extract_lit(stmt.value)
                    if ok:
                        stmt.value = ast.Constant(value=_coerce(overrides[name], cur_val))
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.value is not None
            ):
                name = stmt.target.id
                if not name.startswith("_") and name in overrides and overrides[name] is not None:
                    ok, cur_val = _extract_lit(stmt.value)
                    if ok:
                        stmt.value = ast.Constant(value=_coerce(overrides[name], cur_val))
            new_body.append(stmt)
        node.body = new_body
        return node


tree = _TopLevelParamTransformer().visit(tree)
ast.fix_missing_locations(tree)

sys.path.insert(0, str(script_path.parent))
ns = {"__name__": "__main__", "__file__": str(script_path)}
exec(compile(tree, str(script_path), "exec"), ns)

candidate = None
for var_name in ("result", "shape", "part"):
    if var_name in ns and ns[var_name] is not None:
        candidate = ns[var_name]
        break

if candidate is None:
    raise RuntimeError("PyCAD script must assign a TopoDS_Shape to 'result', 'shape', or 'part'")

if not isinstance(candidate, TopoDS_Shape):
    if hasattr(candidate, "Shape") and callable(candidate.Shape):
        candidate = candidate.Shape()
    elif hasattr(candidate, "wrapped") and isinstance(candidate.wrapped, TopoDS_Shape):
        candidate = candidate.wrapped
    elif hasattr(candidate, "val") and callable(candidate.val):
        inner = candidate.val()
        if hasattr(inner, "wrapped") and isinstance(inner.wrapped, TopoDS_Shape):
            candidate = inner.wrapped

if not isinstance(candidate, TopoDS_Shape) or candidate.IsNull():
    raise RuntimeError("Extracted CAD result is null or not an OpenCASCADE TopoDS_Shape")

if not BRepTools.Write_s(candidate, out_brep):
    raise RuntimeError("BRepTools.Write_s failed to serialize TopoDS_Shape")
"""


def _find_openscad_binary() -> str | None:
    which_bin = shutil.which("openscad")
    if which_bin:
        return which_bin
    win_default = Path(r"C:\Program Files\OpenSCAD\openscad.exe")
    if win_default.is_file():
        return str(win_default)
    return None


def _format_openscad_cli_override(name: str, val: Any) -> str:
    clean_name = str(name)
    if not _VALID_OPENSCAD_VAR_RE.fullmatch(clean_name):
        raise ValueError(f"Invalid OpenSCAD variable name: {name!r}")
    if isinstance(val, bool):
        lit = "true" if val else "false"
    elif isinstance(val, (int, float)):
        lit = repr(val)
    elif isinstance(val, str):
        lit = json.dumps(val)
    else:
        lit = json.dumps(val)
    return f"{clean_name}={lit}"


def _find_python_for_pycad() -> str | None:
    """Return a Python interpreter suitable for running .pycad subprocesses, handling frozen builds."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    candidates: list[str] = []
    env_py = os.environ.get("POLYVAULT_PYTHON", "").strip()
    if env_py:
        candidates.append(env_py)
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    self_exe = os.path.normcase(os.path.abspath(sys.executable)) if sys.executable else ""
    for cand in candidates:
        if os.path.isfile(cand) and os.path.normcase(os.path.abspath(cand)) != self_exe:
            return cand
    return None


def _evaluate_scad_via_cli(
    path: Path,
    effective_params: list[dict[str, Any]],
    overrides: dict[str, Any] | None,
    openscad_bin: str,
    timeout_sec: float,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpd:
        out_stl = Path(tmpd) / "cli_out.stl"
        cmd = [openscad_bin, "-o", str(out_stl)]
        if overrides:
            param_map = {p["name"]: p["value"] for p in effective_params}
            for k, raw in overrides.items():
                if raw is None:
                    continue
                if not _VALID_OPENSCAD_VAR_RE.fullmatch(str(k)):
                    return {
                        "ok": False,
                        "shape": None,
                        "scene": None,
                        "volume_cm3": 0.0,
                        "area_cm2": 0.0,
                        "cad_meta": {},
                        "parameters": effective_params,
                        "engine": "openscad_cli",
                        "error": f"Invalid OpenSCAD override variable name: {k!r}",
                    }
                val = param_map.get(k, raw)
                cmd.extend(["-D", _format_openscad_cli_override(k, val)])
        cmd.append(str(path))
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": effective_params,
                "engine": "openscad_cli",
                "error": f"OpenSCAD CLI timed out after {timeout_sec}s",
            }
        if proc.returncode != 0 or not out_stl.is_file() or out_stl.stat().st_size == 0:
            err = (proc.stderr or proc.stdout or "OpenSCAD CLI compilation failed").strip()
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": effective_params,
                "engine": "openscad_cli",
                "error": err,
            }

        loaded = trimesh.load(str(out_stl), force="scene")
        scene = loaded if isinstance(loaded, trimesh.Scene) else trimesh.Scene(loaded)
        meshes = [
            g for g in scene.geometry.values()
            if isinstance(g, trimesh.Trimesh) and len(g.vertices) > 0 and len(g.faces) > 0
            and np.all(np.isfinite(g.vertices))
        ]
        if not meshes:
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": effective_params,
                "engine": "openscad_cli",
                "error": "OpenSCAD produced an empty or invalid mesh",
            }
        vol_mm3 = sum(abs(float(m.volume)) for m in meshes if m.is_watertight and np.isfinite(m.volume))
        area_mm2 = sum(float(m.area) for m in meshes if np.isfinite(m.area))
        return {
            "ok": True,
            "shape": None,
            "scene": scene,
            "volume_cm3": round(vol_mm3 / 1000.0, 4),
            "area_cm2": round(area_mm2 / 100.0, 4),
            "cad_meta": {"cad_solids": len(meshes), "cad_faces": int(sum(len(m.faces) for m in meshes)), "cad_edges": 0},
            "parameters": effective_params,
            "engine": "openscad_cli",
            "error": "",
        }


def _is_pycad_file(path: Path) -> bool:
    low_name = path.name.lower()
    return low_name.endswith((".pycad", ".cad.py", ".ocp.py", ".cq.py", ".b123d.py"))


def evaluate_parametric_file(
    path: Path,
    overrides: dict[str, Any] | None = None,
    timeout_sec: float = 12.0,
    *,
    allow_subprocess: bool = True,
    source_override: str | None = None,
) -> dict[str, Any]:
    """Evaluate a parametric .scad or .pycad/*.cad.py/*.ocp.py file into an OCP shape & trimesh Scene."""
    from backend.parsers import _tessellate_ocp_shape

    file_path = Path(path)
    if source_override is None and not file_path.is_file():
        return {
            "ok": False,
            "shape": None,
            "scene": None,
            "volume_cm3": 0.0,
            "area_cm2": 0.0,
            "cad_meta": {},
            "parameters": [],
            "engine": "ocp_python" if _is_pycad_file(file_path) else "ocp_scad",
            "error": f"Parametric source file not found: {file_path.name}",
        }

    if source_override is not None:
        if len(source_override.encode("utf-8")) > MAX_PARAMETRIC_SOURCE_BYTES:
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": [],
                "engine": "ocp_python" if _is_pycad_file(file_path) else "ocp_scad",
                "error": f"Parametric source exceeds {MAX_PARAMETRIC_SOURCE_BYTES // 1024} KB limit",
            }
        code = source_override
    else:
        code = file_path.read_text(encoding="utf-8", errors="ignore")

    # 1. OpenSCAD (.scad) evaluation
    if file_path.suffix.lower() == ".scad":
        raw_params = extract_scad_parameters(code)
        effective_params = _apply_overrides_to_params(raw_params, overrides)
        coerced_map = {p["name"]: p["value"] for p in effective_params}
        merged_overrides: dict[str, Any] = {}
        if overrides:
            for k, v in overrides.items():
                if v is not None:
                    merged_overrides[k] = coerced_map.get(k, v)

        try:
            shape = compile_scad_to_ocp_shape(code, overrides=merged_overrides or None)
            scene, vol_cm3, area_cm2, cad_meta = _tessellate_ocp_shape(shape)
            return {
                "ok": True,
                "shape": shape,
                "scene": scene,
                "volume_cm3": round(float(vol_cm3), 4),
                "area_cm2": round(float(area_cm2), 4),
                "cad_meta": cad_meta,
                "parameters": effective_params,
                "engine": "ocp_scad",
                "error": "",
            }
        except Exception as scad_exc:
            if allow_subprocess:
                openscad_bin = _find_openscad_binary()
                if openscad_bin:
                    if source_override is not None:
                        with tempfile.TemporaryDirectory() as tmp_scad_dir:
                            tmp_scad = Path(tmp_scad_dir) / file_path.name
                            tmp_scad.write_text(code, encoding="utf-8")
                            return _evaluate_scad_via_cli(tmp_scad, effective_params, merged_overrides or None, openscad_bin, timeout_sec)
                    return _evaluate_scad_via_cli(file_path, effective_params, merged_overrides or None, openscad_bin, timeout_sec)
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": effective_params,
                "engine": "ocp_scad",
                "error": str(scad_exc),
            }

    # 2. Python OCP (.pycad / *.cad.py / *.ocp.py) isolated subprocess evaluation
    if _is_pycad_file(file_path):
        from OCP.BRep import BRep_Builder
        from OCP.BRepTools import BRepTools
        from OCP.TopoDS import TopoDS_Shape

        raw_params = extract_pycad_parameters(code)
        effective_params = _apply_overrides_to_params(raw_params, overrides)

        if not allow_subprocess:
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": effective_params,
                "engine": "ocp_python",
                "error": "Explicit execution confirmation required",
            }

        python_exe = _find_python_for_pycad()
        if not python_exe:
            return {
                "ok": False,
                "shape": None,
                "scene": None,
                "volume_cm3": 0.0,
                "area_cm2": 0.0,
                "cad_meta": {},
                "parameters": effective_params,
                "engine": "ocp_python",
                "error": "No system Python interpreter found for frozen build; install Python or set POLYVAULT_PYTHON to run .pycad scripts.",
            }

        with tempfile.TemporaryDirectory() as tmpd:
            tmp_brep = Path(tmpd) / "result.brep"
            run_script = file_path
            if source_override is not None:
                run_script = Path(tmpd) / file_path.name
                run_script.write_text(code, encoding="utf-8")
            cmd = [
                python_exe,
                "-c",
                _PYCAD_SUBPROCESS_RUNNER,
                str(run_script),
                json.dumps(overrides or {}),
                str(tmp_brep),
            ]
            env = dict(os.environ)
            if file_path.parent.is_dir():
                prev_pp = env.get("PYTHONPATH", "")
                env["PYTHONPATH"] = f"{file_path.parent}{os.pathsep}{prev_pp}" if prev_pp else str(file_path.parent)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False, env=env)
            except subprocess.TimeoutExpired:
                return {
                    "ok": False,
                    "shape": None,
                    "scene": None,
                    "volume_cm3": 0.0,
                    "area_cm2": 0.0,
                    "cad_meta": {},
                    "parameters": effective_params,
                    "engine": "ocp_python",
                    "error": f"PyCAD subprocess timed out after {timeout_sec}s",
                }

            if proc.returncode != 0 or not tmp_brep.is_file() or tmp_brep.stat().st_size == 0:
                err_msg = (proc.stderr or proc.stdout or "PyCAD subprocess failed").strip()
                return {
                    "ok": False,
                    "shape": None,
                    "scene": None,
                    "volume_cm3": 0.0,
                    "area_cm2": 0.0,
                    "cad_meta": {},
                    "parameters": effective_params,
                    "engine": "ocp_python",
                    "error": err_msg,
                }

            shape = TopoDS_Shape()
            if not BRepTools.Read_s(shape, str(tmp_brep), BRep_Builder()) or shape.IsNull():
                return {
                    "ok": False,
                    "shape": None,
                    "scene": None,
                    "volume_cm3": 0.0,
                    "area_cm2": 0.0,
                    "cad_meta": {},
                    "parameters": effective_params,
                    "engine": "ocp_python",
                    "error": "Failed to deserialize B-Rep output from PyCAD subprocess",
                }

            scene, vol_cm3, area_cm2, cad_meta = _tessellate_ocp_shape(shape)
            return {
                "ok": True,
                "shape": shape,
                "scene": scene,
                "volume_cm3": round(float(vol_cm3), 4),
                "area_cm2": round(float(area_cm2), 4),
                "cad_meta": cad_meta,
                "parameters": effective_params,
                "engine": "ocp_python",
                "error": "",
            }

    return {
        "ok": False,
        "shape": None,
        "scene": None,
        "volume_cm3": 0.0,
        "area_cm2": 0.0,
        "cad_meta": {},
        "parameters": [],
        "engine": "ocp_scad",
        "error": f"Unsupported parametric CAD extension: {file_path.suffix}",
    }


def export_parametric_bytes(
    path: Path,
    overrides: dict[str, Any] | None,
    target_ext: str,
) -> bytes:
    """Evaluate a parametric CAD script with overrides and export STEP, GLB, STL, or 3MF bytes."""
    fmt = target_ext.strip().lower().lstrip(".")
    if fmt not in ("step", "stp", "glb", "stl", "3mf"):
        raise ValueError(f"Unsupported parametric export target format: {target_ext}")

    evaluated = evaluate_parametric_file(Path(path), overrides=overrides)
    if not evaluated["ok"]:
        raise ValueError(evaluated["error"] or "Parametric CAD evaluation failed")

    if fmt in ("step", "stp"):
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

        shape = evaluated.get("shape")
        if shape is None or shape.IsNull():
            raise ValueError("Exact ISO 10303 STEP export requires a native OpenCASCADE B-Rep shape")

        with tempfile.TemporaryDirectory() as tmpd:
            out_step = Path(tmpd) / "parametric_export.step"
            writer = STEPControl_Writer()
            transfer_status = writer.Transfer(shape, STEPControl_AsIs)
            if transfer_status != IFSelect_RetDone:
                raise RuntimeError(f"STEPControl_Writer.Transfer failed with status {transfer_status}")
            write_status = writer.Write(str(out_step))
            if write_status != IFSelect_RetDone or not out_step.is_file():
                raise RuntimeError(f"STEPControl_Writer.Write failed with status {write_status}")
            return out_step.read_bytes()

    scene: trimesh.Scene | None = evaluated.get("scene")
    if scene is None or len(scene.geometry) == 0:
        raise ValueError("Parametric evaluation produced an empty mesh scene")

    exported = scene.export(file_type=fmt)
    if isinstance(exported, str):
        return exported.encode("utf-8")
    if not exported:
        raise RuntimeError(f"Mesh scene export returned empty bytes for .{fmt}")
    return bytes(exported)
