import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const css = readFileSync(new URL("../src/index.css", import.meta.url), "utf8");
const root = css.slice(css.indexOf(":root {"), css.indexOf("}", css.indexOf(":root {")));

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
  ["--clr-surface", "--clr-primary", "white text on filled primary"],
  ["--clr-surface", "--clr-danger", "white text on danger"],
  ["--clr-surface", "--clr-primary-dark", "white text on primary hover"],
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
