# Shared browser UI

`desktop.html` and `js/desktop/` are the Desktop renderer. `mobile.html` and
`js/mobile/` are the active Mobile UI. The older `index.html` entry is retained
for compatibility. API, terminal and other common modules live in `js/shared/`.

Keep shared imports on consistent versioned URLs; changing a URL creates a
separate ES module instance. Scope CSS to its view and preserve the existing
mobile viewport/layout policy. A browser test is not a substitute for device
verification of native keyboard, resize, selection and reconnect behavior.

Desktop and Android builds package this same source tree. Do not edit staged
asset copies. Run the applicable Desktop and Mobile behavior tests for shared
changes. Follow the root workflow and release rules.
