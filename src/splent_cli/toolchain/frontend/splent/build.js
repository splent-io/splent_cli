#!/usr/bin/env node
// splent-build: build one feature's frontend with the SPLENT preset.
//
//   splent-build --feature <name> --assets <dir> [--mode production] [--watch]
//
// It runs in /w/frontend, the feature's frontend/, and writes the bundle to
// <assets>/dist and what the build shipped to <assets>/meta. The CLI starts
// it (feature:compile, feature:release) with the network off: everything a
// build needs is in frontend/node_modules and in this image.

const path = require("node:path");
const { parseArgs } = require("node:util");
const webpack = require("webpack");
const { configFor, PresetError } = require("./preset");

const { values } = parseArgs({
  options: {
    feature: { type: "string" },
    assets: { type: "string" },
    mode: { type: "string", default: "development" },
    watch: { type: "boolean", default: false },
  },
});

if (!values.feature || !values.assets) {
  console.error("usage: splent-build --feature <name> --assets <dir> [--mode production] [--watch]");
  process.exit(2);
}
if (!["development", "production"].includes(values.mode)) {
  console.error(`--mode is development or production, not ${values.mode}`);
  process.exit(2);
}

const prefix = `[${values.feature.replace(/^splent_feature_/, "")}]`;
const say = (line) => console.log(`${prefix} ${line}`);

function report(error, stats) {
  if (error) {
    console.error(`${prefix} ${error.message || error}`);
    return false;
  }
  const text = stats.toString({ preset: "errors-warnings", colors: false });
  for (const line of text.split("\n")) if (line.trim()) console.log(`${prefix} ${line}`);
  if (stats.hasErrors()) {
    say("build failed");
    return false;
  }
  const emitted = stats.compilation.getAssets().map((asset) => asset.name).sort();
  say(`built in ${values.mode} mode in ${stats.endTime - stats.startTime} ms: ${emitted.join(", ") || "nothing"}`);
  return true;
}

let compiler;
try {
  compiler = webpack(
    configFor({
      frontend: process.cwd(),
      assets: path.resolve(values.assets),
      feature: values.feature,
      mode: values.mode,
    })
  );
} catch (error) {
  console.error(`${prefix} ${error instanceof PresetError ? error.message : error.stack || error}`);
  process.exit(1);
}

if (values.watch) {
  say("watching for changes");
  compiler.watch({ aggregateTimeout: 300 }, report);
} else {
  compiler.run((error, stats) => {
    const ok = report(error, stats);
    compiler.close(() => process.exit(ok ? 0 : 1));
  });
}
