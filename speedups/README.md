# jongo-speedups

The optional Rust accelerator for [Jongo](https://github.com/slimboi34/jongo). Don't install
it on its own; ask for it through Jongo's extra, which pins the matching version:

```bash
pip install "jongo[fast]"
```

It provides faster versions of three hot paths: rendering a page's tree to HTML, encoding
JSON responses and the page's hydration data, and parsing multipart forms. Jongo works the
same without it: every accelerated function has a pure-Python twin, the two give identical
results, and Jongo checks the extension against Python at start-up before it uses it.

- `jongo doctor` says whether it is active, and why not.
- `JONGO_PURE=1` turns it off without uninstalling it.
- It is used only when its version equals Jongo's; after upgrading Jongo alone, Jongo runs
  pure Python and `jongo doctor` warns (`J516`) until you run `pip install -U "jongo[fast]"`.
- Free-threaded Python (3.13t, 3.14t) always runs pure Python.

Licensed AGPL-3.0-or-later, like Jongo.
