# WebUI: production build

Constraints on the Vite production build. Read before changing the minifier, chunk grouping or other `webui/vite.config.js` build options.

## Bundling

- Production builds minify with **Terser**, not Vite's default esbuild, which breaks xterm 6 at runtime (`tools/terminal.md`); changing the minifier requires a real built-browser TUI check, not just Vitest.
- Third-party `codeSplitting` groups in `webui/vite.config.js` use `entriesAware` to keep libraries used only by lazy views deferred. Direct dynamic imports (`@xterm/*`, `tldts`) remain outside those groups. Check the full static import graph when changing grouping; individual chunk sizes do not show startup cost.
