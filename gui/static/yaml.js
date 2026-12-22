// Minimal, deterministic YAML emitter for agent profile.yaml.
// Strings are always double-quoted (JSON string syntax is valid YAML
// double-quoted syntax); characters PyYAML treats as non-printable or as
// line breaks are escaped as \uXXXX. Keys are emitted bare and must match
// KEY_RE. Supports objects, arrays, strings, finite numbers, booleans, null.
// A Python port lives in tests/test_gui_e2e.py and the real file is also
// executed with node there (when available) and parsed with PyYAML.

const KEY_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
// Code points escaped as \uXXXX: C1 controls, U+2028/U+2029 (line separators), BOM, U+FFFE/U+FFFF.
function unsafe(n) { return (n >= 0x7f && n <= 0x9f) || n === 0x2028 || n === 0x2029 || n === 0xfeff || n === 0xfffe || n === 0xffff; }

export function quote(s) {
  return Array.from(JSON.stringify(String(s)), (c) => {
    const n = c.charCodeAt(0);
    return c.length === 1 && unsafe(n) ? "\\u" + n.toString(16).padStart(4, "0") : c;
  }).join("");
}

function scalar(v) {
  if (v === null || v === undefined) return "null";
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") {
    if (!Number.isFinite(v)) throw new Error("non-finite number");
    return String(v);
  }
  return quote(v);
}

function isObj(v) { return v !== null && typeof v === "object" && !Array.isArray(v); }

function emit(v, indent, out) {
  const pad = " ".repeat(indent);
  if (isObj(v)) {
    for (const [k, val] of Object.entries(v)) {
      if (val === undefined) continue;
      if (!KEY_RE.test(k)) throw new Error(`unsupported key ${k}`);
      if (isObj(val) && Object.keys(val).length) { out.push(`${pad}${k}:`); emit(val, indent + 2, out); }
      else if (Array.isArray(val) && val.length) { out.push(`${pad}${k}:`); emit(val, indent + 2, out); }
      else out.push(`${pad}${k}: ${isObj(val) ? "{}" : Array.isArray(val) ? "[]" : scalar(val)}`);
    }
  } else if (Array.isArray(v)) {
    for (const item of v) {
      if (isObj(item) && Object.keys(item).length) {
        const sub = [];
        emit(item, indent + 2, sub);
        sub[0] = `${pad}- ${sub[0].slice(indent + 2)}`;
        out.push(...sub);
      } else if (Array.isArray(item) && item.length) {
        throw new Error("nested sequences are not supported");
      } else {
        out.push(`${pad}- ${isObj(item) ? "{}" : Array.isArray(item) ? "[]" : scalar(item)}`);
      }
    }
  } else {
    out.push(pad + scalar(v));
  }
}

export function toYaml(obj) {
  const out = [];
  emit(obj, 0, out);
  return out.join("\n") + "\n";
}
