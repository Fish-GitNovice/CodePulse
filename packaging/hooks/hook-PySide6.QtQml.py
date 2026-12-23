"""Keep QtQml libraries for QtQuickWidgets and WebEngine.

The desktop UI is built from widgets and HTML. It loads no QML documents,
so scanning the whole QML import tree (including incomplete Qt Labs plugins)
only adds build time and unused files. Revisit if a QML UI is introduced.
"""
from PyInstaller.utils.hooks.qt import add_qt6_dependencies

hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
