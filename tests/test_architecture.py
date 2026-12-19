"""Structural rules from docs/ARCHITECTURE.md, checked on the source tree."""

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "recap"
LOG_OWNERS = {"log.py", "cli.py"}


def _modules() -> list[tuple[str, ast.Module]]:
    return [(p.name, ast.parse(p.read_text())) for p in sorted(PACKAGE.rglob("*.py"))]


def test_only_log_module_uses_print_or_stdlib_logging() -> None:
    offenders = []
    for name, tree in _modules():
        if name in LOG_OWNERS:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "print":
                    offenders.append(f"{name}:{node.lineno} print")
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [a.name for a in node.names]
                module = getattr(node, "module", None)
                if "logging" in names or module == "logging":
                    offenders.append(f"{name}:{node.lineno} imports logging; use recap.log")
    assert offenders == [], "log through recap.log (IDs only): " + ", ".join(offenders)


SYSTEM_SCOPE_USERS = {"db.py", "tenancy.py", "queue.py"}


def test_only_tenancy_and_queue_use_system_scope() -> None:
    offenders = []
    for name, tree in _modules():
        if name in SYSTEM_SCOPE_USERS:
            continue
        for node in ast.walk(tree):
            hit = (
                (isinstance(node, ast.Name) and node.id == "system_scope")
                or (isinstance(node, ast.Attribute) and node.attr == "system_scope")
                or (
                    isinstance(node, ast.ImportFrom)
                    and any(a.name == "system_scope" for a in node.names)
                )
            )
            if hit:
                offenders.append(f"{name}:{getattr(node, 'lineno', '?')}")
    assert offenders == [], "system_scope crosses tenants; use tenant_scope: " + ", ".join(
        offenders
    )


def _imports(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names |= {f"{node.module}.{a.name}" for a in node.names}
    return names


SLOW = {f"recap.{m}" for m in ("llm", "extract", "notify")}


def test_webhook_path_imports_nothing_slow() -> None:
    for name, tree in _modules():
        if name in {"api.py", "calls.py"}:
            hits = _imports(tree) & SLOW
            assert hits == set(), f"{name} imports {hits}; webhooks never do slow work"
            assert "anthropic" not in {i.split(".")[0] for i in _imports(tree)}, name


def test_only_retell_module_imports_the_retell_sdk() -> None:
    offenders = [
        name
        for name, tree in _modules()
        if name != "retell.py" and any(i.split(".")[0] == "retell" for i in _imports(tree))
    ]
    assert offenders == [], "the Retell SDK stays behind recap/retell.py: " + ", ".join(offenders)


def test_only_the_signature_dependency_builds_a_verified_body() -> None:
    offenders = [
        f"{name}:{node.lineno}"
        for name, tree in _modules()
        if name != "api.py"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "VerifiedBody")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "VerifiedBody")
        )
    ]
    assert offenders == [], "only api.verified_body may build a VerifiedBody: " + ", ".join(
        offenders
    )


def test_only_llm_module_imports_anthropic() -> None:
    offenders = [
        name
        for name, tree in _modules()
        if name != "llm.py" and any(i.split(".")[0] == "anthropic" for i in _imports(tree))
    ]
    assert offenders == [], "the Anthropic SDK stays behind recap/llm.py: " + ", ".join(offenders)


def _profile_vocabulary() -> set[str]:
    """Open vocabulary from every profile: entity kinds, subtypes, coverage keys. Names that are
    also profile schema keys (such as `caller`) are structure, not vocabulary."""
    from pydantic import BaseModel

    from recap import profile

    schema_keys: set[str] = set()
    pending: list[type[BaseModel]] = [profile.Profile]
    while pending:
        model = pending.pop()
        for name, field in model.model_fields.items():
            schema_keys.add(name)
            for arg in (field.annotation, *getattr(field.annotation, "__args__", ())):
                if isinstance(arg, type) and issubclass(arg, BaseModel) and arg not in pending:
                    pending.append(arg)
    vocabulary: set[str] = set()
    for path in sorted(profile.PROFILES_DIR.glob("*.yaml")):
        p = profile.load_path(path)
        vocabulary |= {k.key for k in p.entity_kinds} | {c.key for c in p.coverage}
        vocabulary |= {s for subtypes in p.event_types.values() for s in subtypes}
    return vocabulary - schema_keys


def test_no_profile_vocabulary_in_code() -> None:
    """Kinds, subtypes and coverage keys are data. Code compares against the profile instead."""
    vocabulary = _profile_vocabulary()
    assert vocabulary, "no profiles found"
    offenders = [
        f"{name}:{node.lineno} {node.value!r}"
        for name, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in vocabulary
    ]
    assert offenders == [], "profile vocabulary hardcoded in code: " + ", ".join(offenders)
