"""AWS Cedar policy parser and evaluator for FogLine alert dispatch guardrails."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_CEDAR_PATH = Path(__file__).resolve().parent.parent / "policies" / "alert_guardrails.cedar"


@dataclass
class CedarRule:
    policy_id: str
    effect: str
    actions: Optional[List[str]]
    when_expr: str


@dataclass
class CedarDecision:
    decision: str
    determining_policies: List[str]
    matched_permits: List[str]
    matched_forbids: List[str]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _strip_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def parse_cedar_rules(policy_text: str) -> List[CedarRule]:
    cleaned = _strip_comments(policy_text)
    pattern = re.compile(
        r'(?:@id\("([^"]+)"\)\s*)?(permit|forbid)\s*\((.*?)\)\s*(?:when\s*\{(.*?)\})?\s*;',
        re.DOTALL,
    )
    rules: List[CedarRule] = []
    for idx, m in enumerate(pattern.finditer(cleaned), start=1):
        pid = m.group(1) or f"policy-{idx}"
        effect = m.group(2).strip()
        scope = m.group(3).strip()
        when_expr = (m.group(4) or "true").strip()
        eq_m = re.search(r'action\s*==\s*Action::"([^"]+)"', scope)
        actions = [eq_m.group(1)] if eq_m else None
        rules.append(CedarRule(policy_id=pid, effect=effect, actions=actions, when_expr=when_expr))
    return rules


def _resolve_token(tok: str, env: Dict[str, Any]) -> Any:
    tok = tok.strip()
    if tok == "true":
        return True
    if tok == "false":
        return False
    if tok == "null":
        return None
    if (tok.startswith('"') and tok.endswith('"')) or (tok.startswith("'") and tok.endswith("'")):
        return tok[1:-1]
    try:
        return float(tok) if "." in tok else int(tok)
    except ValueError:
        pass
    cur: Any = env
    for part in tok.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


class _CedarExprParser:
    def __init__(self, expr: str, env: Dict[str, Any]):
        token_re = re.compile(
            r'\s*(\|\||&&|==|!=|>=|<=|>|<|\(|\)|!|"[^"]*"|\'[^\']*\'|[A-Za-z_][A-Za-z0-9_.]*|-?\d+(?:\.\d+)?)'
        )
        self.tokens: List[str] = []
        idx = 0
        while idx < len(expr):
            if expr[idx].isspace():
                idx += 1
                continue
            m = token_re.match(expr, idx)
            if not m:
                raise ValueError(f"Invalid Cedar token near: {expr[idx:idx + 20]}")
            self.tokens.append(m.group(1))
            idx = m.end()
        self.pos = 0
        self.env = env

    def peek(self) -> Optional[str]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def consume(self) -> str:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> bool:
        return bool(self._or()) if self.tokens else True

    def _or(self) -> Any:
        val = self._and()
        while self.peek() == "||":
            self.consume()
            right = self._and()
            val = bool(val) or bool(right)
        return val

    def _and(self) -> Any:
        val = self._unary()
        while self.peek() == "&&":
            self.consume()
            right = self._unary()
            val = bool(val) and bool(right)
        return val

    def _unary(self) -> Any:
        if self.peek() == "!":
            self.consume()
            return not bool(self._unary())
        return self._cmp()

    def _cmp(self) -> Any:
        left = self._primary()
        op = self.peek()
        if op in ("==", "!=", ">=", "<=", ">", "<"):
            self.consume()
            right = self._primary()
            if op == "==":
                return left == right
            if op == "!=":
                return left != right
            if left is None or right is None:
                return False
            if op == ">=":
                return float(left) >= float(right)
            if op == "<=":
                return float(left) <= float(right)
            if op == ">":
                return float(left) > float(right)
            if op == "<":
                return float(left) < float(right)
        return left

    def _primary(self) -> Any:
        tok = self.peek()
        if tok == "(":
            self.consume()
            val = self._or()
            if self.peek() == ")":
                self.consume()
            return val
        if tok is None:
            return False
        self.consume()
        return _resolve_token(tok, self.env)


class CedarGuardrailEngine:
    """Evaluates alert dispatch against alert_guardrails.cedar using forbid-overrides-permit."""

    def __init__(self, policy_path: Optional[Path] = None):
        path = Path(policy_path or os.environ.get("FOGLINE_CEDAR_PATH", DEFAULT_CEDAR_PATH))
        self.policy_text = path.read_text(encoding="utf-8")
        self.rules = parse_cedar_rules(self.policy_text)

    def evaluate_alert(self, resource: Dict[str, Any]) -> CedarDecision:
        env = {"principal": {"id": "fogline-dispatcher", "role": "AlertDispatcher"}, "resource": resource}
        permits: List[str] = []
        forbids: List[str] = []

        for rule in self.rules:
            if rule.actions is not None and "SendConnectionAlert" not in rule.actions:
                continue
            if _CedarExprParser(rule.when_expr, env).parse():
                if rule.effect == "permit":
                    permits.append(rule.policy_id)
                elif rule.effect == "forbid":
                    forbids.append(rule.policy_id)

        if forbids:
            return CedarDecision(
                decision="DENY",
                determining_policies=forbids,
                matched_permits=permits,
                matched_forbids=forbids,
                reason=f"Blocked by Cedar guardrail: {', '.join(forbids)}",
            )
        if permits:
            return CedarDecision(
                decision="ALLOW",
                determining_policies=permits,
                matched_permits=permits,
                matched_forbids=[],
                reason=f"Authorized by Cedar policy: {', '.join(permits)}",
            )
        return CedarDecision(
            decision="DENY",
            determining_policies=[],
            matched_permits=[],
            matched_forbids=[],
            reason="Default-deny: connection within safe threshold.",
        )
