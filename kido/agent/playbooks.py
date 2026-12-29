"""Short repair playbooks for common vulnerability classes.

A playbook is picked when the task names its CWE or describes the class in words, and is added to the task
prompt. Each one says how to reproduce the problem, where fixes usually belong, and which fixes look right
but do not hold. They are guidance from Kido, not from the evidence, and at most two are added to a prompt.
"""

import re

MAX_PLAYBOOKS = 2

PLAYBOOKS = [
    ("Path traversal", {22, 23, 35, 59, 73}, r"path traversal|directory traversal|zip ?slip|\.\./|arbitrary file (read|write)",
     """- Reproduce with a name containing ../, an absolute path, an encoded form (%2e%2e%2f, ..%5c) and, on
  Windows paths, a backslash. Archives: an entry named ../x or /x, and a symlink entry pointing outside.
- Fix where the path is joined: resolve the final path (realpath, Path.resolve, filepath.Clean + Rel,
  path.resolve) and check it is still inside the base directory, comparing whole path segments.
- Fails: stripping "../" once (....// survives), checking the input before decoding, a startswith check on
  strings (/base-other passes /base), fixing one of several handlers that read files, and checking the top
  object but not the nested ones written the same way (dependencies, sub-archives, included files)."""),
    ("Command injection", {77, 78, 88}, r"command injection|os command|shell injection|argument injection",
     """- Reproduce with ; | & $( ) ` and a newline in the input, and with an argument starting with - (option
  injection, e.g. --upload-pack=). Also writes the user controls that land where a tool reads its own
  configuration or hooks (a repository's .git/config or .git/hooks, under any spelling of the path):
  those run commands later.
- Fix by not using a shell: pass an argument list (execFile/spawn without shell, subprocess with a list,
  exec.Command with separate args) and put -- before user arguments where the tool supports it.
- Fails: escaping or blocklisting characters, quoting by hand, and leaving shell=True with a "sanitized" value."""),
    ("Prototype pollution", {1321}, r"prototype pollution|__proto__",
     """- Reproduce with keys __proto__, constructor and prototype (also nested: a.__proto__.x, constructor.prototype.x),
  then check ({}).polluted.
- Fix in every merge, set-by-path and clone helper: skip those keys, or build with Object.create(null) /
  Map, and check own properties with Object.prototype.hasOwnProperty.call.
- Fails: blocking only __proto__ (constructor.prototype still works), and fixing one of several helpers."""),
    ("ReDoS", {1333, 185}, r"redos|regular expression denial|catastrophic backtracking|inefficient regular expression",
     """- Reproduce by timing the regex on a long input built to make it backtrack (e.g. "a" * 30000 + "!")
  and compare with a short one.
- Fix the pattern: remove nested or overlapping quantifiers ((a+)+, (a|a)*, \\s*\\s*), anchor it, or replace it
  with plain string handling. Bounding input length is a fallback, not the fix.
- Fails: a timeout around the match, and rewrites with the same ambiguity in another form."""),
    ("Server-side request forgery", {918}, r"\bssrf\b|server-side request forgery",
     """- Reproduce with internal targets: 127.0.0.1, localhost, [::1], 169.254.169.254, 0.0.0.0, decimal or
  octal IPs (2130706433), and a redirect from an allowed host to an internal one.
- Fix by resolving the host and checking the resolved address (not the string) against private and
  link-local ranges, at connect time; recheck on every redirect or disable redirects.
- Fails: string blocklists, checking before DNS resolution only (rebinding), and ignoring redirects."""),
    ("Cross-site scripting", {79, 80, 83, 87}, r"cross[- ]site scripting|\bxss\b",
     """- Reproduce with <script>, an event handler (<img src=x onerror=...>), a javascript: URL, and a quote that
  breaks out of an attribute.
- Fix at output, for the context: HTML escaping in text, attribute escaping with quotes, URL scheme
  allowlists for href/src, and a vetted sanitizer for rich HTML.
- Fails: removing "<script" only, escaping for the wrong context, and sanitizing on input then
  concatenating into HTML elsewhere."""),
    ("SQL and query injection", {89, 90, 943, 564}, r"sql injection|nosql injection|ldap injection|query injection",
     """- Reproduce with a quote, a comment (-- or #), a UNION and, for NoSQL, an object such as {"$ne": null}.
- Fix with parameterized queries or the driver's placeholders; allowlist identifiers (columns, order
  direction) that cannot be parameters; reject non-scalar values where scalars are expected.
- The same holds for any structured string built from input (a DSN or connection string, a URL, a header,
  an option name): every field interpolated into it can inject its delimiters, not only the one reported.
- Fails: escaping quotes by hand, fixing one query when the same builder is used elsewhere, and validating
  one field of a structured string while the others are interpolated the same way."""),
    ("Unsafe deserialization", {502}, r"deserializ|unsafe (yaml|pickle)|gadget chain",
     """- Reproduce with a payload that instantiates a type (pickle __reduce__, YAML !!python/object, Java
  gadget, JSON type hints such as @type or $type).
- Fix by using a safe loader (yaml.safe_load, JSON without type hints) or an explicit allowlist of types.
- Fails: blocklisting a few gadget classes, and validating after the object has been built."""),
    ("XML external entities", {611, 776, 827}, r"\bxxe\b|xml external entit|billion laughs|entity expansion",
     """- Reproduce with a DOCTYPE declaring an external entity (file:///etc/passwd) and with nested entity
  expansion.
- Fix in the parser setup: disable DTDs and external entities (defusedxml in Python, the secure-processing
  features in Java, noent off in libxml).
- Fails: filtering the document text, and configuring one of several parser factories."""),
    ("Open redirect", {601}, r"open redirect|unvalidated redirect",
     """- Reproduce with //evil.example, https:evil.example, /\\evil.example, \\\\evil.example, an encoded scheme and a
  userinfo trick (https://trusted@evil.example), through every handler that redirects (login, logout,
  trailing-slash and canonicalizing redirects), not only the reported one.
- Fix by allowing only relative paths that start with a single / not followed by / or \\, or by checking the
  parsed host against an allowlist.
- Fails: startswith("/") alone, and checking the raw string instead of the parsed URL."""),
    ("Missing authorization", {284, 285, 639, 862, 863, 287, 306}, r"authori[sz]ation bypass|missing authori|"
     r"access control|insecure direct object|\bidor\b|authentication bypass",
     """- Reproduce by calling the endpoint as another user, without credentials, and with another user's id.
- Fix in the handler or the shared guard every route goes through, checking ownership of the object, not
  just that a user is logged in.
- Credentials: check what a token or key was issued for (issuer, audience, application, owner) and that it
  belongs to the acting account, including when it is added or imported (a key or token already tied to
  another account must be refused). Treat a verification error as a refusal.
- Fails: hiding the link in the UI, checking only on one of several routes to the same action, accepting a
  token because its signature is valid without checking what it was issued for, and failing open."""),
    ("Denial of service (crash)", {248, 400, 754, 755, 770}, r"denial of service|uncaught exception|"
     r"process to (error|crash|exit)|unhandled (error|exception|rejection)",
     """- Reproduce with malformed input through every way the parser or library reports failure: an
  exception, an error callback or return value, a null or partial result. Check that the process (or
  server) is still serving after the request.
- Fix where the result is used: handle the error result and reject the request with a client error;
  bound sizes and counts where the cost grows with input.
- Fails: handling one failure shape (a null result) while the same parser reports others another way
  (an error argument, a thrown exception), and catching the error but carrying on with the bad value."""),
    ("Memory safety", {119, 120, 121, 122, 125, 787, 190, 191, 416, 415, 476}, r"buffer overflow|out[- ]of[- ]bounds|"
     r"use[- ]after[- ]free|double free|integer overflow|null pointer dereference",
     """- Reproduce with lengths at and just past each boundary, zero, negative and maximum values, and the
  shortest malformed input.
- Fix where the length is computed or trusted: check sizes before copying or indexing, with arithmetic
  that cannot overflow; free once and clear the pointer.
- Fails: a check after the access, a check on one of several callers, and a check that itself overflows."""),
]

_COMPILED = [(title, cwes, re.compile(pattern, re.I), text) for title, cwes, pattern, text in PLAYBOOKS]

# Code that each class of vulnerability usually lives in: the operation untrusted input must not reach
# unchecked (the sink), or the guard that should stop it. Localization ranks lines that match these, in files
# the task text already points at, above other lines there.
SINKS = {
    "Path traversal": r"\b(open|readFile\w*|createReadStream|writeFile\w*|sendFile|send_file|send_from_directory|"
                      r"path\.(join|resolve)|os\.path\.join|filepath\.(Join|Clean)|extract(all)?|unzip|ZipEntry|getEntry|"
                      r"new File|Paths\.get)\b",
    "Command injection": r"\b(exec|execSync|spawn|spawnSync|system|popen|subprocess\.\w+|Runtime\.getRuntime|"
                         r"ProcessBuilder|exec\.Command|child_process)\b|shell\s*=\s*True",
    "Prototype pollution": r"__proto__|\bconstructor\b|\bprototype\b|\b(merge|extend|assign|deep\w*|clone|setPath|set)\s*\(|"
                           r"\w+\s*\[\s*\w+\s*\]\s*=",
    "ReDoS": r"\b(RegExp|re\.(compile|match|search|sub|fullmatch|findall)|regexp\.(MustCompile|Compile)|Pattern\.compile)\b|"
             r"\(\?:?[^)]*[+*]\)[+*]",
    "Server-side request forgery": r"\b(fetch|axios|requests\.(get|post|request)|urlopen|http\.(Get|Post|NewRequest)|"
                                   r"HttpClient|urllib\w*|got|request|net\.Dial\w*)\s*\(",
    "Cross-site scripting": r"innerHTML|outerHTML|dangerouslySetInnerHTML|\.html\(|document\.write|v-html|\|\s*safe\b|"
                            r"mark_safe|Markup\(|template\.HTML|\b(escape|sanitize)\w*\s*\(",
    "SQL and query injection": r"\b(query|execute|executemany|raw|cursor|prepare|createQuery|createStatement|"
                               r"Statement|\$where|find(One)?)\s*\(|\bSELECT\b|\bINSERT\b|\bUPDATE\b|\bWHERE\b",
    "Unsafe deserialization": r"pickle\.loads?|yaml\.(load|unsafe_load)|unserialize|ObjectInputStream|readObject|"
                              r"Unmarshal|deserializ\w*|BinaryFormatter|\beval\s*\(|enableDefaultTyping|@type",
    "XML external entities": r"DocumentBuilder\w*|SAXParser\w*|XMLInputFactory|XMLReader|etree|lxml|parseString|"
                             r"xml\.dom|DOMParser|libxml\w*|resolve_entities|DTD",
    "Open redirect": r"\bredirect\w*\s*\(|sendRedirect|\bLocation\b|location\.href|\bnext\b|return_?to|redirect_?(uri|url)",
    "Missing authorization": r"\b(authori[sz]e\w*|permission\w*|is_?admin|has_?role|role|owner\w*|current_?user|"
                             r"login_required|requireAuth\w*|middleware|session)\b",
    "Memory safety": r"\b(memcpy|memmove|strcpy|strncpy|strcat|sprintf|malloc|realloc|alloca|copy_from_user|"
                     r"unsafe|get_unchecked)\b|\[\s*\w+\s*[+-]\s*\w+\s*\]",
}
_SINKS = {title: re.compile(pattern) for title, pattern in SINKS.items()}


def sinks(goal, evidence=""):
    """``[(title, compiled pattern)]`` for the vulnerability classes the task names (see ``select``)."""
    return [(title, _SINKS[title]) for title, _ in select(goal, evidence) if title in _SINKS]


def select(goal, evidence=""):
    """The playbooks that match the task: CWE numbers first, then words. At most ``MAX_PLAYBOOKS``."""
    text = f"{goal or ''}\n{str(evidence or '')[:20000]}"
    cwes = {int(n) for n in re.findall(r"CWE-(\d{1,4})", text, re.I)}
    chosen = [p for p in _COMPILED if p[1] & cwes]
    chosen += [p for p in _COMPILED if p not in chosen and p[2].search(text)]
    return [(title, body) for title, _, _, body in chosen[:MAX_PLAYBOOKS]]


def render(goal, evidence=""):
    selected = select(goal, evidence)
    if not selected:
        return ""
    return "\n\n".join(f"Repair playbook ({title}; Kido's guidance, not part of the evidence):\n{body}"
                       for title, body in selected)
