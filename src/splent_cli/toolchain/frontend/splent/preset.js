// The SPLENT preset: the webpack configuration of a feature's frontend/.
//
// A feature brings frontend/package.json, whose "splent" block names its
// entries, and at most a frontend/webpack.extra.js, merged over this with
// webpack-merge. Everything else is the same for every feature, so two
// features built here never collide on one page: each has a uniqueName and
// a chunk loading global of its own, and its chunks carry a content hash.

const fs = require("node:fs");
const path = require("node:path");
const MiniCssExtractPlugin = require("mini-css-extract-plugin");
const TerserPlugin = require("terser-webpack-plugin");
const { merge } = require("webpack-merge");
const { SplentPlugin } = require("./plugin");
const SINGLETONS = require("./singletons.json");

const TOOLCHAIN_MODULES = path.resolve(__dirname, "..", "node_modules");
const ENTRY_TYPES = ["classic", "module"];

class PresetError extends Error {}

function readPackage(frontend) {
  const file = path.join(frontend, "package.json");
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    throw new PresetError(`frontend/package.json cannot be read: ${error.message}`);
  }
}

// splent.entries, each as {import, type}. An entry written as a string is
// a classic script. Without the key, the feature's assets/js/scripts.js,
// named after the feature.
function entriesOf(pkg, short) {
  const declared = (pkg.splent || {}).entries;
  const entries = declared === undefined ? { [short]: "./js/scripts.js" } : declared;
  if (typeof entries !== "object" || entries === null || Array.isArray(entries)) {
    throw new PresetError('splent.entries must be an object: {"<name>": "./js/<file>.js"}');
  }
  const normalized = {};
  for (const [name, value] of Object.entries(entries)) {
    const entry = typeof value === "string" ? { import: value } : { ...value };
    entry.type = entry.type || "classic";
    if (typeof entry.import !== "string") {
      throw new PresetError(`splent.entries.${name} names no file to import`);
    }
    if (!ENTRY_TYPES.includes(entry.type)) {
      throw new PresetError(
        `splent.entries.${name} is of type "${entry.type}": use "classic" or "module"`
      );
    }
    normalized[name] = entry;
  }
  return normalized;
}

// The singletons the shell sets as globals, the only ones a feature can
// take as peers. The others of the registry (dropzone) are bundled by the
// one feature that provides them, and product:validate checks it is one.
const SHELL_SINGLETONS = Object.fromEntries(
  Object.entries(SINGLETONS).filter(([, singleton]) => singleton.provider === "shell")
);

// A peer is imported, never bundled: its root becomes the global the
// registry of singletons names, which its provider (the shell) sets. A path
// inside it would bundle a part of a second copy, so it stops the build.
function externalsFor(peers) {
  const names = Object.keys(peers);
  return ({ request }, callback) => {
    for (const peer of names) {
      const singleton = SHELL_SINGLETONS[peer];
      if (request === peer) {
        if (!singleton) {
          return callback(
            new PresetError(
              `${peer} is a peerDependency, but no shell provides it: the shell's ` +
                `singletons are ${Object.keys(SHELL_SINGLETONS).join(", ")}. Make it a ` +
                "dependency, which the bundle then ships."
            )
          );
        }
        return callback(null, singleton.global, "window");
      }
      if (request.startsWith(`${peer}/`)) {
        return callback(
          new PresetError(
            `"${request}" imports a part of ${peer}, which the shell provides whole` +
              (singleton ? ` as window.${singleton.global}` : "") +
              `. Import it from "${peer}" itself, for example ` +
              `import { Modal } from "${peer}".`
          )
        );
      }
    }
    return callback();
  };
}

// What splent.vendored serves from assets/dist, copied there as it is: a
// file the feature keeps in frontend/ (its "from"), or the one the CLI
// fetched into frontend/vendored/ and checked against its sha256. Terser
// leaves them alone: a third party's file ships unmodified.
function vendoredCopies(pkg, frontend) {
  const patterns = [];
  for (const entry of (pkg.splent || {}).vendored || []) {
    if (!entry || typeof entry.path !== "string" || !entry.path.startsWith("dist/")) continue;
    const name = entry.name || entry.path;
    const from = entry.from
      ? path.resolve(frontend, entry.from)
      : path.join(frontend, "vendored", path.basename(entry.path));
    if (!from.startsWith(frontend + path.sep)) {
      throw new PresetError(`splent.vendored ${name}: from names ${entry.from}, outside frontend/`);
    }
    if (!fs.existsSync(from)) {
      throw new PresetError(
        `splent.vendored ${name}: ${path.relative(frontend, from)} is not in frontend/. ` +
          (entry.from
            ? "It is a file the feature keeps: add it."
            : "splent feature:compile fetches it, and so does the release.")
      );
    }
    patterns.push({
      from,
      to: entry.path.slice("dist/".length),
      toType: "file",
      info: { minimized: true },
    });
  }
  return patterns;
}

function presetConfig({ frontend, assets, feature, mode }) {
  const pkg = readPackage(frontend);
  const short = feature.replace(/^splent_feature_/, "");
  const entries = entriesOf(pkg, short);
  const types = new Set(Object.values(entries).map((entry) => entry.type));
  if (types.size > 1) {
    throw new PresetError(
      "splent.entries mixes classic and module entries, and one build writes " +
        "one kind: give every entry the same type."
    );
  }
  const module = types.has("module");
  const production = mode === "production";
  const featureModules = path.join(frontend, "node_modules");

  return {
    mode,
    context: frontend,
    entry: Object.fromEntries(
      Object.entries(entries).map(([name, entry]) => [name, path.resolve(assets, entry.import)])
    ),
    output: {
      path: path.join(assets, "dist"),
      // The name the templates load, [name].bundle.js; chunks carry their
      // content hash, which the ?v= of a page's URL does not reach.
      filename: "[name].bundle.js",
      chunkFilename: "[name].[contenthash].js",
      assetModuleFilename: "assets/[name].[contenthash][ext]",
      uniqueName: feature,
      chunkLoadingGlobal: `splentChunk_${feature}`,
      publicPath: "auto",
      module,
      // assets/dist is the build's and only the build's: what a former
      // build wrote does not stay beside what this one wrote.
      clean: true,
    },
    experiments: { outputModule: module },
    target: ["web", "es2020"],
    // Inline in development: the asset route never serves a .map.
    devtool: production ? false : "inline-source-map",
    resolve: {
      // The feature's own node_modules, by its absolute path, and nothing
      // above it: no product's node_modules, no other feature's.
      modules: [featureModules],
      extensions: [".js", ".mjs", ".json"],
    },
    resolveLoader: { modules: [TOOLCHAIN_MODULES] },
    externals: externalsFor(pkg.peerDependencies || {}),
    module: {
      rules: [
        {
          // A package's own imports resolve the way Node resolves them, so
          // a version npm nested under another package is found there.
          include: featureModules,
          resolve: { modules: ["node_modules"] },
        },
        { test: /\.css$/i, use: [MiniCssExtractPlugin.loader, "css-loader"] },
        {
          test: /\.(woff2?|ttf|eot|otf|png|jpe?g|gif|webp|avif|svg)$/i,
          type: "asset/resource",
        },
      ],
    },
    plugins: [
      ...copies(vendoredCopies(pkg, frontend)),
      // A stylesheet is a file of its own: a <style> a script injects has no
      // nonce, so a Content-Security-Policy refuses it.
      new MiniCssExtractPlugin({
        filename: "[name].css",
        chunkFilename: "[name].[contenthash].css",
      }),
      new SplentPlugin({
        frontend,
        assets,
        feature,
        mode,
        pkg,
        singletons: SHELL_SINGLETONS,
        entryTypes: Object.fromEntries(
          Object.entries(entries).map(([name, entry]) => [name, entry.type])
        ),
      }),
    ],
    optimization: production
      ? {
          // The license comments go to <bundle>.LICENSE.txt, which the
          // bundle's first line names.
          minimizer: [new TerserPlugin({ extractComments: true })],
        }
      : {},
    performance: { hints: false },
    infrastructureLogging: { level: "warn" },
  };
}

function copies(patterns) {
  if (!patterns.length) return [];
  const CopyPlugin = require("copy-webpack-plugin");
  return [new CopyPlugin({ patterns })];
}

// The preset with frontend/webpack.extra.js over it, when the feature has
// one: an object, or a function of (preset, {mode, feature}) that returns
// what to merge.
function configFor(options) {
  const preset = presetConfig(options);
  const extraFile = path.join(options.frontend, "webpack.extra.js");
  if (!fs.existsSync(extraFile)) return preset;
  const extra = require(extraFile);
  const own =
    typeof extra === "function"
      ? extra(preset, { mode: options.mode, feature: options.feature })
      : extra;
  return merge(preset, own || {});
}

module.exports = { configFor, presetConfig, entriesOf, externalsFor, vendoredCopies, PresetError };
