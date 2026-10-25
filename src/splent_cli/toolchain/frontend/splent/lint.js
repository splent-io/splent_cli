// What a feature's own code reads from the page without declaring it.
//
// Every build lints the feature's modules (its assets/, never a package of
// node_modules) with eslint's no-undef, against the globals a browser
// defines and the ones the page has because something declared them:
//
//   - SPLENT, the framework's runtime (SPLENT.ready, the features' APIs);
//   - a singleton the shell provides, once the feature takes it as a peer
//     or declares its capability in splent.shell (bootstrap, feather);
//   - the global of what the feature provides itself, and of what it
//     consumes from another (its first segment: CodeMirror, SPLENT);
//   - webpack's own, __webpack_public_path__ and __webpack_nonce__.
//
// A name read from nowhere else is an error, which the build reports with
// its file and line. In a module, a script in strict mode, assigning to it
// throws too, so this is what stops a bundle that only fails in the
// browser. A name the page has for a reason none of the above says is
// declared in the file that reads it, with the reason:
//
//   // splent-global: Plotly loaded by the product's own layout
//
// eslint's own comments (/* global */, eslint-disable) are not read: that
// line is the only way to add a name, and it says why.

const SUPPRESSION = /\/\/\s*splent-global:\s*([A-Za-z_$][\w$]*)(?:[ \t]+(\S[^\n]*))?/g;
const WEBPACK = { __webpack_public_path__: "writable", __webpack_nonce__: "writable" };

// {name: why} of the page globals a feature declares (see above).
function pageGlobals(pkg, singletons) {
  const splent = pkg.splent || {};
  const peers = pkg.peerDependencies || {};
  const shell = splent.shell || {};
  const found = { SPLENT: "the SPLENT runtime" };
  for (const [name, singleton] of Object.entries(singletons)) {
    const declared = shell[singleton.capability];
    const capability =
      declared && (singleton.capability !== "icons" || declared === singleton.global);
    if (peers[name] || capability) {
      found[singleton.global] = `the shell's ${singleton.capability}`;
    }
  }
  for (const [name, entry] of Object.entries(splent.provides || {})) {
    if (entry && typeof entry.global === "string") {
      found[entry.global] = `what it provides as ${name}`;
    }
  }
  for (const [name, entry] of Object.entries(splent.consumes || {})) {
    const from = entry && entry.feature ? ` from ${entry.feature}` : "";
    found[name.split(".")[0]] = `what it consumes${from}`;
  }
  return found;
}

// The `// splent-global: Name reason` lines of TEXT, and what is wrong
// with them (a line without a reason).
function suppressions(text) {
  const names = {};
  const problems = [];
  for (const match of text.matchAll(SUPPRESSION)) {
    const line = text.slice(0, match.index).split("\n").length;
    if (!match[2] || !match[2].trim()) {
      problems.push({ line, message: `splent-global: ${match[1]} gives no reason` });
      continue;
    }
    names[match[1]] = match[2].trim();
  }
  return { names, problems };
}

class Lint {
  constructor(pkg, singletons) {
    // eslint lives in the toolchain's node_modules: required here, so the
    // functions above load anywhere.
    const { Linter } = require("eslint");
    this.browser = require("globals");
    this.linter = new Linter();
    this.page = pageGlobals(pkg, singletons);
    this.used = new Map();
  }

  // The problems of one module's source, each {line, column, message}.
  // FILENAME is relative to the feature's root, the way eslint matches it.
  // MODULE is an ES module (strict, import and export) or a script, which
  // webpack still wraps in a function with require, module and exports.
  check(text, filename, { module }) {
    const { names, problems } = suppressions(text);
    const declared = { ...WEBPACK };
    for (const name of [...Object.keys(this.page), ...Object.keys(names)]) {
      declared[name] = "writable";
    }
    const config = {
      languageOptions: {
        ecmaVersion: "latest",
        sourceType: module ? "module" : "script",
        globals: {
          ...this.browser.browser,
          ...(module ? {} : this.browser.commonjs),
          ...declared,
        },
      },
      linterOptions: { noInlineConfig: true, reportUnusedDisableDirectives: "off" },
      rules: { "no-undef": "error" },
    };
    let messages = this.linter.verify(text, config, { filename });
    if (!module && messages.some((message) => message.fatal)) {
      // webpack reads a file with import.meta and no import or export as a
      // script it can still bundle; eslint only parses it as a module.
      config.languageOptions.sourceType = "module";
      messages = this.linter.verify(text, config, { filename });
    }
    const found = [...problems];
    for (const message of messages) {
      // A file the configuration did not reach is linted by nothing, which
      // is a failure of the build, not a pass.
      if (message.severity === 2 || message.fatal || message.ruleId === null) {
        found.push({
          line: message.line,
          column: message.column,
          message: message.message,
        });
      }
    }
    for (const name of this.readsOf(declared)) {
      const why = names[name] || this.page[name];
      if (why) this.used.set(name, why);
    }
    return found;
  }

  // The DECLARED names the code just verified reads, from the scope
  // eslint built for it.
  readsOf(declared) {
    const source = this.linter.getSourceCode && this.linter.getSourceCode();
    const scope = source && source.scopeManager && source.scopeManager.globalScope;
    if (!scope) return [];
    return scope.variables
      .filter((variable) => declared[variable.name] && variable.references.length)
      .map((variable) => variable.name);
  }

  // {name: why} of the page globals the code read, for the manifest.
  report() {
    return Object.fromEntries([...this.used.entries()].sort(([a], [b]) => a.localeCompare(b)));
  }
}

module.exports = { Lint, pageGlobals, suppressions };
