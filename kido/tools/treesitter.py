"""Parsing with tree-sitter, when its grammars are installed (the optional ``treesitter`` extra).

Each language comes from its own official grammar wheel (``tree-sitter-java`` and so on), installed
with Kido: nothing is downloaded at run time. A language whose grammar is missing falls back to the
line-based recognizer in ``kido.tools.repository``.

``analyze`` returns, for one file:
- symbols: classes, functions and methods with their full line span and enclosing class or type;
- references: every identifier use (not the names being declared), with its line;
- errors: parse errors and missing tokens, for the syntax check.
"""

import importlib
import threading
from functools import lru_cache

# Suffix -> (grammar module, function returning the language).
GRAMMARS = {
    ".java": ("tree_sitter_java", "language"),
    ".cs": ("tree_sitter_c_sharp", "language"),
    ".go": ("tree_sitter_go", "language"),
    ".rs": ("tree_sitter_rust", "language"),
    ".js": ("tree_sitter_javascript", "language"), ".jsx": ("tree_sitter_javascript", "language"),
    ".mjs": ("tree_sitter_javascript", "language"), ".cjs": ("tree_sitter_javascript", "language"),
    ".ts": ("tree_sitter_typescript", "language_typescript"), ".mts": ("tree_sitter_typescript", "language_typescript"),
    ".cts": ("tree_sitter_typescript", "language_typescript"), ".tsx": ("tree_sitter_typescript", "language_tsx"),
    ".c": ("tree_sitter_c", "language"),
    # Headers are parsed as C++, which accepts nearly all C.
    ".h": ("tree_sitter_cpp", "language"), ".cc": ("tree_sitter_cpp", "language"), ".cpp": ("tree_sitter_cpp", "language"),
    ".cxx": ("tree_sitter_cpp", "language"), ".hpp": ("tree_sitter_cpp", "language"), ".hh": ("tree_sitter_cpp", "language"),
    ".hxx": ("tree_sitter_cpp", "language"),
    ".rb": ("tree_sitter_ruby", "language"), ".rake": ("tree_sitter_ruby", "language"),
    ".gemspec": ("tree_sitter_ruby", "language"),
    ".php": ("tree_sitter_php", "language_php"),
    ".scala": ("tree_sitter_scala", "language"), ".sc": ("tree_sitter_scala", "language"),
}

CLASS_NODES = {
    "class_declaration", "interface_declaration", "enum_declaration", "record_declaration", "struct_declaration",
    "annotation_type_declaration", "trait_declaration", "namespace_declaration", "file_scoped_namespace_declaration",
    "type_spec", "struct_item", "enum_item", "trait_item", "union_item", "mod_item", "class", "module",
    "class_specifier", "struct_specifier", "union_specifier", "enum_specifier", "namespace_definition",
    "class_definition", "object_definition", "trait_definition", "enum_definition", "type_alias_declaration",
    "abstract_class_declaration",
}
FUNCTION_NODES = {
    "method_declaration", "constructor_declaration", "function_declaration", "function_item", "method_definition",
    "function_definition", "method", "singleton_method", "generator_function_declaration", "local_function_statement",
    "function_signature_item", "method_signature", "abstract_method_signature", "destructor_declaration",
    "operator_declaration",
}
# Containers that give methods their parent without being symbols themselves (Rust impl blocks).
CONTAINER_ONLY = {"impl_item"}
IDENTIFIERS = {"identifier", "field_identifier", "type_identifier", "property_identifier", "constant", "name",
               "simple_identifier", "shorthand_property_identifier", "namespace_identifier",
               "package_identifier", "private_property_identifier"}
MAX_SOURCE = 8000
MAX_REFERENCES = 20000


# A Parser parses one thing at a time ("the parser is already in use" otherwise), and parallel attempts parse
# from several threads, so each thread keeps its own. Languages are immutable and shared.
_THREAD = threading.local()


@lru_cache(maxsize=None)
def _language(module, function):
    try:
        from tree_sitter import Language
        grammar = importlib.import_module(module)
    except ImportError:
        return None
    return Language(getattr(grammar, function)())


def _parser(module, function):
    language = _language(module, function)
    if language is None:
        return None
    parsers = _THREAD.__dict__.setdefault("parsers", {})
    if (module, function) not in parsers:
        from tree_sitter import Parser
        parsers[(module, function)] = Parser(language)
    return parsers[(module, function)]


def parser_for(path):
    spec = GRAMMARS.get("." + str(path).rsplit(".", 1)[-1].lower()) if "." in str(path) else None
    return _parser(*spec) if spec else None


def available(path):
    return parser_for(path) is not None


def _text(node):
    return node.text.decode("utf-8", errors="replace")


def _name_node(node):
    name = node.child_by_field_name("name")
    if name is None and node.type == "impl_item":
        name = node.child_by_field_name("type")
    if name is None and node.type == "variable_declarator":
        name = node.child_by_field_name("name")
    if name is None:
        # C and C++ functions: the name sits at the end of a chain of declarators.
        declarator = node.child_by_field_name("declarator")
        while declarator is not None and declarator.type not in IDENTIFIERS and declarator.type != "qualified_identifier":
            declarator = declarator.child_by_field_name("declarator")
        name = declarator
    while name is not None and name.type in {"qualified_identifier", "scope_resolution", "scoped_identifier"}:
        last = name.child_by_field_name("name")
        if last is None:
            break
        name = last
    if name is None:
        # Grammars without a name field: the first identifier child.
        name = next((child for child in node.named_children if child.type in IDENTIFIERS), None)
    return name


def _is_function_variable(node):
    """``const handler = (req) => ...`` and ``let f = function () {}`` define functions too."""
    value = node.child_by_field_name("value")
    return node.type == "variable_declarator" and value is not None and value.type in {
        "arrow_function", "function_expression", "function", "generator_function"}


def _receiver(node):
    """A Go method's receiver type: ``func (s *Server) Handle()`` belongs to Server."""
    receiver = node.child_by_field_name("receiver") if node.type == "method_declaration" else None
    stack = [receiver] if receiver is not None else []
    while stack:
        current = stack.pop()
        if current.type == "type_identifier":
            return _text(current)
        stack.extend(reversed(current.named_children))
    return None


def analyze(path, text):
    """{"symbols": [(name, kind, start, end, source, parent)], "references": [(name, line)],
    "errors": [{"line", "message"}], "has_error": bool}, or None when no grammar is installed."""
    parser = parser_for(path)
    if parser is None:
        return None
    source = text.encode("utf-8")
    tree = parser.parse(source)
    lines = text.splitlines()
    symbols, references, declared, errors = [], set(), set(), []
    # Depth-first, keeping the enclosing class or type for each node.
    stack = [(tree.root_node, None)]
    while stack:
        node, parent = stack.pop()
        kind = None
        if node.type in CLASS_NODES and (node.type not in {"class_specifier", "struct_specifier", "union_specifier",
                                                            "enum_specifier"} or node.child_by_field_name("body")):
            kind = "class"
        elif node.type in FUNCTION_NODES or _is_function_variable(node):
            kind = "function"
        child_parent = parent
        if kind or node.type in CONTAINER_ONLY:
            name_node = _name_node(node)
            if name_node is not None:
                name = _text(name_node)
                declared.add((name_node.start_byte, name_node.end_byte))
                if kind:
                    owner = _receiver(node) or parent
                    start, end = node.start_point[0] + 1, node.end_point[0] + 1
                    body = "\n".join(lines[start - 1:end])
                    symbols.append((name, kind, start, end, body[:MAX_SOURCE], owner))
                if kind == "class" or node.type in CONTAINER_ONLY:
                    child_parent = name
        elif node.type in IDENTIFIERS and len(references) < MAX_REFERENCES:
            if (node.start_byte, node.end_byte) not in declared and len(node.text) > 1:
                references.add((_text(node), node.start_point[0] + 1))
        if (node.is_error or node.is_missing) and len(errors) < 5:
            errors.append(_error(node))
        stack.extend((child, child_parent) for child in reversed(node.children))
    symbols.sort(key=lambda symbol: symbol[2])
    return {"symbols": symbols, "references": sorted(references, key=lambda item: (item[1], item[0])),
            "errors": errors, "has_error": tree.root_node.has_error}


def _error(node):
    line = node.start_point[0] + 1
    if node.is_missing:
        return {"line": line, "message": f"missing '{node.type}'"}
    snippet = " ".join(_text(node).split())[:40]
    return {"line": line, "message": f"syntax error near '{snippet}'" if snippet else "syntax error"}


def parse_errors(path, text, limit=5):
    """Parse errors and missing tokens (at most ``limit``), or None when no grammar is installed."""
    parser = parser_for(path)
    if parser is None:
        return None
    errors, stack = [], [parser.parse(text.encode("utf-8")).root_node]
    while stack and len(errors) < limit:
        node = stack.pop()
        if node.is_error or node.is_missing:
            errors.append(_error(node))
            continue
        # Only subtrees that contain an error are worth walking.
        stack.extend(child for child in reversed(node.children) if child.has_error or child.is_missing)
    return errors
