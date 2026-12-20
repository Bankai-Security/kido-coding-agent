// Precise navigation for JavaScript and TypeScript through the TypeScript language service.
// Usage: node navigate_ts.js '{"root": ..., "file": ..., "line": 1-based, "column": 0-based,
//                              "action": "definition"|"references"|"type", "search": [module dirs]}'
// Prints one JSON object: {"locations": [{"file", "line"}], "text"} or {"error"}.
"use strict";
const fs = require("fs");
const path = require("path");

const request = JSON.parse(process.argv[2]);
let ts = null;
// TypeScript 7 (the native port) has no JavaScript language service API: skip it and keep looking.
for (const base of [request.root, ...(request.search || [])]) {
  try {
    const candidate = require(require.resolve("typescript", { paths: [base] }));
    if (typeof candidate.createLanguageService === "function") { ts = candidate; break; }
  } catch (error) { /* next */ }
}
if (!ts) {
  console.log(JSON.stringify({ error: "no typescript package with the language service API (TypeScript 5 or 6) found" }));
  process.exit(0);
}

const EXTENSIONS = new Set([".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"]);
const SKIP = new Set(["node_modules", ".git", "dist", "build", "coverage"]);
const MAX_FILES = 5000;

function walk(directory, out) {
  let entries = [];
  try { entries = fs.readdirSync(directory, { withFileTypes: true }); } catch (error) { return out; }
  for (const entry of entries) {
    if (out.length >= MAX_FILES) break;
    const full = path.join(directory, entry.name);
    if (entry.isDirectory()) { if (!SKIP.has(entry.name) && !entry.name.startsWith(".")) walk(full, out); }
    else if (EXTENSIONS.has(path.extname(entry.name)) && !entry.name.endsWith(".d.ts")) out.push(full);
  }
  return out;
}

const root = path.resolve(request.root);
const file = path.resolve(request.file);
const files = request.action === "references" ? walk(root, []) : [file];
if (!files.includes(file)) files.push(file);
const options = { allowJs: true, checkJs: false, jsx: ts.JsxEmit.Preserve, target: ts.ScriptTarget.ES2022,
                  module: ts.ModuleKind.CommonJS, moduleResolution: ts.ModuleResolutionKind.Node10,
                  esModuleInterop: true, skipLibCheck: true, noEmit: true };
const host = {
  getScriptFileNames: () => files,
  getScriptVersion: () => "1",
  getScriptSnapshot: (name) => fs.existsSync(name) ? ts.ScriptSnapshot.fromString(fs.readFileSync(name, "utf8")) : undefined,
  getCurrentDirectory: () => root,
  getCompilationSettings: () => options,
  getDefaultLibFileName: (o) => ts.getDefaultLibFilePath(o),
  fileExists: ts.sys.fileExists, readFile: ts.sys.readFile, readDirectory: ts.sys.readDirectory,
  directoryExists: ts.sys.directoryExists, getDirectories: ts.sys.getDirectories,
};
const service = ts.createLanguageService(host, ts.createDocumentRegistry());
const program = service.getProgram();
const source = program.getSourceFile(file);
if (!source) {
  console.log(JSON.stringify({ error: "could not load the file" }));
  process.exit(0);
}
const position = ts.getPositionOfLineAndCharacter(source, request.line - 1, request.column);

function where(fileName, start) {
  const target = program.getSourceFile(fileName) || ts.createSourceFile(fileName, fs.readFileSync(fileName, "utf8"),
                                                                        ts.ScriptTarget.Latest);
  return { file: path.resolve(fileName), line: target.getLineAndCharacterOfPosition(start).line + 1 };
}

let result;
if (request.action === "definition") {
  const found = service.getDefinitionAtPosition(file, position) || [];
  result = { locations: found.map((d) => where(d.fileName, d.textSpan.start)) };
} else if (request.action === "references") {
  const found = service.getReferencesAtPosition(file, position) || [];
  result = { locations: found.map((r) => where(r.fileName, r.textSpan.start)) };
} else {
  const info = service.getQuickInfoAtPosition(file, position);
  result = { locations: [], text: info ? (ts.displayPartsToString(info.displayParts) +
             (info.documentation && info.documentation.length ? "\n" + ts.displayPartsToString(info.documentation) : "")) : "" };
}
console.log(JSON.stringify(result));
