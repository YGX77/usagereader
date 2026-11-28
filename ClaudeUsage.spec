# PyInstaller build spec:  pyinstaller ClaudeUsage.spec   ->  dist/ClaudeUsage(.exe)
a = Analysis(
    ["usagereader.py"],
    datas=[("dashboard.html", "."), ("vendor/chart.umd.min.js", "vendor")],
    excludes=["tkinter", "unittest", "pydoc", "test"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas,
    name="ClaudeUsage",
    console=True,   # the console window is the "server is running" indicator; close it to quit
    upx=False,
)
