#!/usr/bin/env node
// splent-legacy-config <webpack.config.js>: what a legacy config says, as JSON.
//
// feature:frontend-init reads it to move a feature to frontend/: its entry
// and output become splent.entries, and its aliases and resolve.modules
// into assets/vendor become npm dependencies. A config is code, so it is
// evaluated here, in the toolchain, and only the parts that move are
// printed; whatever else it sets is named in "other", for a person to carry
// over to webpack.extra.js.

const path = require("node:path");

const KNOWN = new Set(["entry", "output", "resolve", "mode", "devtool", "experiments"]);
const KNOWN_OUTPUT = new Set(["filename", "path", "module"]);
const KNOWN_RESOLVE = new Set(["alias", "modules", "fallback"]);
const KNOWN_EXPERIMENTS = new Set(["outputModule"]);

const file = process.argv[2];
if (!file) {
  console.error("usage: splent-legacy-config <webpack.config.js>");
  process.exit(2);
}

let config = require(path.resolve(file));
if (typeof config === "function") config = config({}, { mode: "production" });

const other = [];
for (const key of Object.keys(config)) if (!KNOWN.has(key)) other.push(key);
const output = config.output || {};
for (const key of Object.keys(output)) if (!KNOWN_OUTPUT.has(key)) other.push(`output.${key}`);
const resolve = config.resolve || {};
for (const key of Object.keys(resolve)) if (!KNOWN_RESOLVE.has(key)) other.push(`resolve.${key}`);
const experiments = config.experiments || {};
for (const key of Object.keys(experiments)) {
  if (!KNOWN_EXPERIMENTS.has(key)) other.push(`experiments.${key}`);
}

const entry = config.entry;
const plain = (value) => (typeof value === "string" ? value : null);
console.log(
  JSON.stringify({
    entry: typeof entry === "string" ? { main: entry } : entry || {},
    filename: plain(output.filename),
    module: Boolean(output.module || experiments.outputModule),
    alias: Object.fromEntries(
      Object.entries(resolve.alias || {}).map(([key, value]) => [key, plain(value)])
    ),
    modules: (resolve.modules || []).filter((value) => typeof value === "string"),
    fallback: resolve.fallback || {},
    other,
  })
);
