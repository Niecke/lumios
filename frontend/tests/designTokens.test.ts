import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const css = readFileSync(new URL("../src/index.css", import.meta.url), "utf8").replace(
  /\/\*[\s\S]*?\*\//g,
  "",
);

// Body of the block opened by `selector {`, matching nested braces.
function block(selector: string): string {
  const start = css.indexOf(`${selector} {`);
  assert.ok(start >= 0, `${selector} block missing`);
  const open = css.indexOf("{", start);
  let depth = 0;
  for (let i = open; i < css.length; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}" && --depth === 0) return css.slice(open + 1, i);
  }
  assert.fail(`${selector} block not closed`);
}

const root = block(":root");

function token(name: string): string {
  const m = root.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})\\s*;`));
  assert.ok(m, `token ${name} missing in :root`);
  return m[1];
}

function luminance(hex: string): number {
  const [r, g, b] = [1, 3, 5]
    .map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const pairs: [string, string, string][] = [
  ["--clr-on-primary", "--clr-primary", "text on filled primary"],
  ["--clr-surface", "--clr-primary", "primary text on surface"],
  ["--clr-on-primary", "--clr-primary-dark", "text on primary hover"],
  ["--clr-surface", "--clr-danger", "white text on danger"],
  ["--clr-background", "--clr-primary", "primary text on background"],
  ["--clr-surface", "--clr-on-surface-var", "secondary text on surface"],
  ["--clr-background", "--clr-on-surface-var", "secondary text on background"],
  ["--clr-surface", "--clr-warning", "warning text on surface"],
];

for (const [a, b, label] of pairs) {
  test(`contrast >= 4.5: ${label}`, () => {
    const ratio = contrast(token(a), token(b));
    assert.ok(ratio >= 4.5, `${a} / ${b} is ${ratio.toFixed(2)}:1`);
  });
}

// The lightbox backdrop is translucent; blend it over white, its lightest possible underlay.
function lightboxBackdrop(): string {
  const m = block(".lightbox").match(/background:\s*rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)/);
  assert.ok(m, ".lightbox background rgba missing");
  const alpha = Number(m[4]);
  return (
    "#" +
    [m[1], m[2], m[3]]
      .map((c) => Math.round(Number(c) * alpha + 255 * (1 - alpha)).toString(16).padStart(2, "0"))
      .join("")
  );
}

test("contrast >= 4.5: warning-on-dark text on lightbox backdrop", () => {
  const ratio = contrast(token("--clr-warning-on-dark"), lightboxBackdrop());
  assert.ok(ratio >= 4.5, `--clr-warning-on-dark / lightbox is ${ratio.toFixed(2)}:1`);
});

// The quota bar at 75-99 % must not look like the normal primary fill.
test("warning fill is distinguishable from the primary fill", () => {
  const ratio = contrast(token("--clr-warning-fill"), token("--clr-primary"));
  assert.ok(ratio >= 1.5, `--clr-warning-fill / --clr-primary is ${ratio.toFixed(2)}:1`);
});

test("no class selector has lost its block name", () => {
  const broken = css.match(/(^|[\s,}])\.-[\w-]*/gm) ?? [];
  assert.deepEqual(broken, [], "selector starting with `.-` (block name lost)");
});

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sourceFiles(path);
    return /\.(tsx?|css)$/.test(name) ? [path] : [];
  });
}

test("every var(--clr-*) used in src is defined in :root", () => {
  const defined = new Set([...root.matchAll(/(--clr-[\w-]+)\s*:/g)].map((m) => m[1]));
  const missing = new Set<string>();
  for (const file of sourceFiles(fileURLToPath(new URL("../src", import.meta.url)))) {
    for (const m of readFileSync(file, "utf8").matchAll(/var\(\s*(--clr-[\w-]+)/g)) {
      if (!defined.has(m[1])) missing.add(`${m[1]} (${file})`);
    }
  }
  assert.deepEqual([...missing], [], "colour tokens used but not defined in :root");
});
