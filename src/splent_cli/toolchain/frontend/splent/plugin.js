// The SPLENT plugin: what a build of a feature wrote, and what it shipped.
//
// Every build lints the feature's own modules first (lint.js): a global of
// the page the code reads and never declared stops it.
//
// After every build, watch rebuilds included, it writes
// assets/meta/manifest.json: the files of assets/dist with their hashes,
// the entries, and the packages webpack put in them. That list comes from
// the modules of the chunks, not from the lock: the lock marks peers as
// runtime dependencies, sometimes has no license field, and does not see
// the webpack runtime or a loader's helpers, which ship all the same. A
// production build also writes assets/meta/third_party.json, with the
// license texts of those packages, which only this container can read: the
// toolchain's own packages live in its image.

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const NAME = "SplentPlugin";
const SCHEMA = 1;
const LICENSE_FILE = /^(licen[cs]e|notice|copying)(\.|$|-)/i;

function sha(algorithm, bytes) {
  return crypto.createHash(algorithm).update(bytes).digest("hex");
}

// A package.json's license as one SPDX expression: the "license" string,
// the old {type} object, or the old "licenses" array, whose entries are
// alternatives.
function licenseOf(pkg) {
  if (typeof pkg.license === "string") return pkg.license;
  if (pkg.license && typeof pkg.license.type === "string") return pkg.license.type;
  if (Array.isArray(pkg.licenses)) {
    const types = pkg.licenses
      .map((entry) => (typeof entry === "string" ? entry : entry && entry.type))
      .filter(Boolean);
    if (types.length === 1) return types[0];
    if (types.length > 1) return `(${types.join(" OR ")})`;
  }
  return null;
}

// The directory of the package a file belongs to: the path up to the last
// node_modules/<name> (or node_modules/@scope/<name>) segment.
function packageDir(file) {
  const parts = file.split(path.sep);
  const at = parts.lastIndexOf("node_modules");
  if (at < 0 || at + 1 >= parts.length) return null;
  const length = parts[at + 1].startsWith("@") ? 3 : 2;
  if (at + length > parts.length) return null;
  return parts.slice(0, at + length).join(path.sep);
}

// The license files a wheel carries in its .dist-info (licenses/, and the
// LICENSE, COPYING and NOTICE files older wheels keep beside METADATA), by
// their path inside it. A wheel is a zip: its central directory, at the
// end, names each file and where its bytes start.
function wheelLicenses(file) {
  const zlib = require("node:zlib");
  const data = fs.readFileSync(file);
  const end = data.lastIndexOf(Buffer.from([0x50, 0x4b, 0x05, 0x06]));
  if (end < 0) return {};
  const found = {};
  let at = data.readUInt32LE(end + 16);
  for (let left = data.readUInt16LE(end + 10); left > 0; left--) {
    if (data.readUInt32LE(at) !== 0x02014b50) break;
    const method = data.readUInt16LE(at + 10);
    const size = data.readUInt32LE(at + 20);
    const nameLength = data.readUInt16LE(at + 28);
    const local = data.readUInt32LE(at + 42);
    const name = data.toString("utf8", at + 46, at + 46 + nameLength);
    at += 46 + nameLength + data.readUInt16LE(at + 30) + data.readUInt16LE(at + 32);
    if (!/^[^/]+\.dist-info\/(licenses\/.+|(licen[cs]e|copying|notice)[^/]*)$/i.test(name)) {
      continue;
    }
    const start = local + 30 + data.readUInt16LE(local + 26) + data.readUInt16LE(local + 28);
    const bytes = data.subarray(start, start + size);
    found[name] = (method === 8 ? zlib.inflateRawSync(bytes) : bytes).toString("utf8");
  }
  return found;
}

// Whether PROVIDES, a feature's splent.provides, names SINGLETON's
// capability under the global the registry gives it: the feature is then
// the one that sets it on the page.
function providesSingleton(provides, singleton) {
  const entry = provides[singleton.capability];
  return Boolean(entry && typeof entry === "object" && entry.global === singleton.global);
}

class SplentPlugin {
  constructor({ frontend, assets, feature, mode, pkg, singletons, entryTypes }) {
    this.frontend = frontend;
    this.assets = assets;
    this.feature = feature;
    this.mode = mode;
    this.pkg = pkg;
    this.singletons = singletons;
    this.entryTypes = entryTypes;
    this.packages = new Map();
  }

  apply(compiler) {
    compiler.hooks.thisCompilation.tap(NAME, (compilation) => {
      // A singleton is the shell's to provide. Bundling a copy of it, which
      // happens when it is a dependency instead of a peer, puts a second
      // Bootstrap on the page with handlers of its own on document. The
      // feature that provides it, its capability under the global the
      // registry names, is the shell, and bundles the one copy.
      const provides = (this.pkg.splent || {}).provides || {};
      // The feature's own code reads no global of the page it did not
      // declare (lint.js), checked once every module is built.
      compilation.hooks.finishModules.tap(NAME, (modules) => {
        this.globals = this.lint(compilation, modules);
      });
      compilation.hooks.afterSeal.tap(NAME, () => {
        for (const found of this.bundled(compilation)) {
          const singleton = this.singletons[found.name];
          if (singleton && !providesSingleton(provides, singleton)) {
            const { WebpackError } = compiler.webpack;
            compilation.errors.push(
              new WebpackError(
                `${found.name} is a singleton the shell provides, as window.` +
                  `${singleton.global}: move it from dependencies to ` +
                  `peerDependencies in frontend/package.json. Only the feature ` +
                  `that is the shell bundles it, and it says so in ` +
                  `splent.provides: "${singleton.capability}": ` +
                  `{"global": "${singleton.global}", ...}.`
              )
            );
          }
        }
      });
    });

    compiler.hooks.done.tap(NAME, (stats) => {
      if (stats.hasErrors()) return;
      const compilation = stats.compilation;
      const meta = path.join(this.assets, "meta");
      fs.mkdirSync(meta, { recursive: true });
      const bundled = this.bundled(compilation);
      const manifest = this.manifest(compilation, bundled, compiler.webpack.version);
      fs.writeFileSync(
        path.join(meta, "manifest.json"),
        JSON.stringify(manifest, null, 2) + "\n"
      );
      if (this.mode === "production") {
        fs.writeFileSync(
          path.join(meta, "third_party.json"),
          JSON.stringify(this.thirdParty(bundled), null, 2) + "\n"
        );
      }
    });
  }

  // eslint's no-undef over the feature's own modules, each problem an
  // error of the build. What the code read of the page, for the manifest.
  lint(compilation, modules) {
    const { WebpackError } = compilation.compiler.webpack;
    const { Lint } = require("./lint");
    const lint = new Lint(this.pkg, this.singletons);
    const root = path.dirname(this.frontend);
    for (const module of modules) {
      const file = module.resource && module.resource.split("?")[0];
      if (!file || !this.isOwnCode(file)) continue;
      const esm =
        module.type === "javascript/esm" ||
        Boolean(module.buildMeta && module.buildMeta.exportsType === "namespace");
      const text = fs.readFileSync(file, "utf8");
      const relative = path.relative(root, file);
      for (const problem of lint.check(text, relative, { module: esm })) {
        const where = `${relative}:${problem.line}:${problem.column || 1}`;
        compilation.errors.push(
          new WebpackError(
            `${where}: ${problem.message} A global of the page is declared where ` +
              "it comes from (a peerDependency, splent.shell, splent.consumes), " +
              "or with a line // splent-global: <name> <why>."
          )
        );
      }
    }
    return lint.report();
  }

  // A JavaScript file of the feature's assets/, not of a package.
  isOwnCode(file) {
    if (!/\.[cm]?js$/.test(file)) return false;
    if (file.split(path.sep).includes("node_modules")) return false;
    return file.startsWith(this.assets + path.sep);
  }

  // Every package with a file in the build: the modules of the chunks
  // (inside a concatenated module too), the files a plugin copied from a
  // package, and the webpack runtime of every JavaScript chunk.
  bundled(compilation) {
    const dirs = new Set();
    const visit = (module) => {
      if (module.modules) module.modules.forEach(visit);
      if (module.resource) {
        const dir = packageDir(module.resource.split("?")[0]);
        if (dir) dirs.add(dir);
      }
    };
    for (const chunk of compilation.chunks) {
      for (const module of compilation.chunkGraph.getChunkModulesIterable(chunk)) {
        visit(module);
      }
    }
    for (const asset of compilation.getAssets()) {
      const source = asset.info && asset.info.sourceFilename;
      if (!source) continue;
      const dir = packageDir(path.resolve(compilation.compiler.context, source));
      if (dir) dirs.add(dir);
    }
    const found = [...dirs].map((dir) => this.describe(dir)).filter(Boolean);
    const hasRuntime = [...compilation.chunks].some(
      (chunk) => chunk.hasRuntime() && [...chunk.files].some((f) => /\.[cm]?js$/.test(f))
    );
    if (hasRuntime) {
      found.push(this.describe(path.dirname(require.resolve("webpack/package.json"))));
    }
    const seen = new Set();
    return found
      .filter((entry) => {
        const key = `${entry.name}@${entry.version}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .sort((a, b) => a.name.localeCompare(b.name) || a.version.localeCompare(b.version));
  }

  describe(dir) {
    if (this.packages.has(dir)) return this.packages.get(dir);
    let entry = null;
    try {
      const pkg = JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8"));
      if (pkg.name && pkg.version) {
        entry = {
          name: pkg.name,
          version: pkg.version,
          license: licenseOf(pkg),
          origin: dir.startsWith(path.join(this.frontend, "node_modules") + path.sep)
            ? "feature"
            : "toolchain",
          dir,
        };
      }
    } catch (error) {
      // A directory under node_modules without a readable package.json is
      // part of another package (a nested build folder), not one of its own.
    }
    this.packages.set(dir, entry);
    return entry;
  }

  manifest(compilation, bundled, webpackVersion) {
    const dist = path.join(this.assets, "dist");
    const production = this.mode === "production";
    const files = {};
    for (const name of compilation.getAssets().map((asset) => asset.name).sort()) {
      const file = path.join(dist, name);
      if (!fs.existsSync(file)) continue;
      const bytes = fs.readFileSync(file);
      files[name] = { size: bytes.length, sha256: sha("sha256", bytes) };
      if (production) {
        files[name].sha384 = crypto.createHash("sha384").update(bytes).digest("base64");
      }
    }
    const entries = {};
    for (const [name, entrypoint] of compilation.entrypoints) {
      const own = entrypoint.getFiles().filter((file) => files[file]);
      entries[name] = {
        type: this.entryTypes[name],
        js: own.filter((file) => /\.[cm]?js$/.test(file)),
        css: own.filter((file) => file.endsWith(".css")),
      };
    }
    const splent = this.pkg.splent || {};
    const lock = path.join(this.frontend, "package-lock.json");
    return {
      schema: SCHEMA,
      feature: this.feature,
      mode: this.mode,
      entries,
      files,
      bundled: bundled.map(({ name, version, license, origin }) => ({
        name,
        version,
        license,
        origin,
      })),
      peers: this.pkg.peerDependencies || {},
      shell: splent.shell || {},
      provides: splent.provides || {},
      consumes: splent.consumes || {},
      csp: splent.csp || {},
      globals: this.globals || {},
      toolchain: {
        image: process.env.SPLENT_TOOLCHAIN_IMAGE || null,
        context: process.env.SPLENT_TOOLCHAIN || null,
        node: process.versions.node,
        npm: process.env.SPLENT_NPM_VERSION || null,
        webpack: webpackVersion,
      },
      lock_sha256: fs.existsSync(lock) ? sha("sha256", fs.readFileSync(lock)) : null,
    };
  }

  // The license texts of what shipped, and what the feature declares it
  // vendors outside npm, for the release's license gate and its SBOM. A
  // package published without its license file takes the one the feature
  // keeps for it in frontend/, by splent.licenseTexts ({package: path}).
  thirdParty(bundled) {
    const texts = (dir) => {
      const found = {};
      for (const name of fs.readdirSync(dir).sort()) {
        const file = path.join(dir, name);
        if (LICENSE_FILE.test(name) && fs.statSync(file).isFile()) {
          found[name] = fs.readFileSync(file, "utf8");
        }
      }
      return found;
    };
    // {package: path, or [paths]}, for a package or a vendored file.
    const declared = (this.pkg.splent || {}).licenseTexts || {};
    const packages = bundled.map(({ name, version, license, origin, dir }) => {
      const pkg = JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8"));
      const repository =
        typeof pkg.repository === "string" ? pkg.repository : (pkg.repository || {}).url;
      return {
        name,
        version,
        license,
        origin,
        homepage: pkg.homepage || null,
        repository: repository || null,
        texts: { ...texts(dir), ...this.declaredText(declared[name]) },
      };
    });
    const vendored = ((this.pkg.splent || {}).vendored || []).map((entry) => ({
      ...entry,
      texts: {
        ...(entry.path ? this.vendoredTexts(entry.path) : {}),
        ...this.declaredText(declared[entry.name]),
      },
    }));
    return { schema: SCHEMA, feature: this.feature, packages, vendored };
  }

  // The license files the feature keeps in frontend/ for a package
  // published without them, by its name: one path or a list. Nothing
  // outside frontend/ is read.
  declaredText(relative) {
    if (Array.isArray(relative)) {
      return Object.assign({}, ...relative.map((one) => this.declaredText(one)));
    }
    if (typeof relative !== "string") return {};
    const file = path.resolve(this.frontend, relative);
    if (!file.startsWith(this.frontend + path.sep) || !fs.existsSync(file)) {
      throw new Error(
        `splent.licenseTexts names ${relative}, which is not a file in frontend/`
      );
    }
    return { [path.basename(file)]: fs.readFileSync(file, "utf8") };
  }

  // The license files of a vendored file: those a wheel carries in its
  // .dist-info, or those beside a file, or inside a vendored folder.
  vendoredTexts(relative) {
    const target = path.resolve(this.assets, relative);
    if (!fs.existsSync(target)) return {};
    if (target.endsWith(".whl")) return wheelLicenses(target);
    const dir = fs.statSync(target).isDirectory() ? target : path.dirname(target);
    const found = {};
    for (const name of fs.readdirSync(dir).sort()) {
      const file = path.join(dir, name);
      if (/licen[cs]e|notice|copying/i.test(name) && fs.statSync(file).isFile()) {
        found[name] = fs.readFileSync(file, "utf8");
      }
    }
    return found;
  }
}

module.exports = { SplentPlugin, licenseOf, packageDir, providesSingleton, wheelLicenses };
