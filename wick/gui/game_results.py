"""Search public game estimates locally after an explicit download."""

import os

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QAbstractItemView, QDialog, QHeaderView, QLineEdit, QTableWidget, QTableWidgetItem

from ..cleanup import game_results
from ..formats import plural
from .dialogs import dialog_buttons, dialog_layout
from .style import Size, Type
from .widgets import button, text


class _ResultItem(QTableWidgetItem):
    def __lt__(self, other):
        return self.data(Qt.ItemDataRole.UserRole) < other.data(Qt.ItemDataRole.UserRole)


class GameResultsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Community Results")
        self.resize(Size.INSPECTOR_W * 2 + Size.ROW * 2, Size.ROW * 14)
        self.data = game_results.load()
        self.reply = None
        self.manager = QNetworkAccessManager(self)
        layout = dialog_layout(self, "Community Results", "How much space other people saved by compressing each "
                                                          "game, from CompactGUI's public results. Your results may "
                                                          "differ. Only the public list is downloaded, and nothing "
                                                          "about your games is sent.")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search game names or Steam IDs")
        self.search.setAccessibleName("Search community games")
        self.search.textChanged.connect(self.fill)
        layout.addWidget(self.search)
        self.table = QTableWidget(0, 6)
        self.table.setAccessibleName("Community game compression estimates")
        self.table.setHorizontalHeaderLabels(["Game", "Steam ID", "XPRESS4K", "XPRESS8K", "XPRESS16K", "LZX"])
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 6):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in range(2, 6):
            if (heading := self.table.horizontalHeaderItem(column)) is not None:
                heading.setToolTip("Space saved. Hover over a result to see how many people reported it.")
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        self.note = text("", Type.FOOTNOTE, secondary=True, wrap=True)   # how the download is going
        layout.addWidget(self.note)
        self.download_button = button("Download / Refresh Public Results")
        self.download_button.clicked.connect(self.fetch)
        source = button("Source / Contribute…", "", None, "Open CompactGUI's public results and contribution information")
        source.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(game_results.PAGE)))
        layout.addLayout(dialog_buttons(self, None, "Close", left=(self.download_button, source)))
        self.fill()

    def fill(self):
        query = self.search.text().casefold()
        rows = [(key, game) for key, game in self.data.items() if query in game["name"].casefold() or query in str(key)]
        rows = sorted(rows, key=lambda pair: pair[1]["name"])[:500]
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(rows))
        for i, (key, game) in enumerate(rows):
            for column, (value, order) in enumerate(((game["name"], game["name"].casefold()), (str(key), int(key)))):
                item = _ResultItem(value)
                item.setData(Qt.ItemDataRole.UserRole, order)
                item.setToolTip(value)
                self.table.setItem(i, column, item)
            for column, mode in enumerate(game_results.MODES, 2):
                result = game["modes"].get(mode)
                saving = 1 - result["ratio"] if result else -1.0
                item = _ResultItem(f"{saving:.0%}" if result else "No data")
                item.setData(Qt.ItemDataRole.UserRole, saving)
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if result:
                    count = result["samples"]
                    item.setToolTip(f"{saving:.0%} saved ({plural(count, 'sample')})")
                else:
                    item.setToolTip("No community results for this algorithm")
                self.table.setItem(i, column, item)
        self.table.setSortingEnabled(True)

    def fetch(self):
        if self.reply is not None:
            return
        if os.environ.get('WICK_NO_NETWORK'):
            self.note.setText('Network access is disabled.')
            return
        self.download_button.setEnabled(False)
        self.note.setText('Downloading public results… Your installed-game list stays on this PC.')
        self.content = bytearray()
        self.download_error = ''
        request = QNetworkRequest(QUrl(game_results.URL))
        request.setTransferTimeout(15000)
        self.reply = self.manager.get(request)
        self.reply.readyRead.connect(self.read)
        self.reply.finished.connect(self.download_finished)

    def read(self):
        if self.reply is None:
            return
        self.content.extend(bytes(self.reply.readAll()))
        if len(self.content) > game_results.LIMIT:
            self.download_error = 'Download exceeded the size limit'
            self.reply.abort()

    def download_finished(self):
        reply = self.reply
        if reply is None:
            return
        try:
            if self.download_error or reply.error() != QNetworkReply.NetworkError.NoError:
                raise RuntimeError(self.download_error or reply.errorString())
            self.read()
            self.received(game_results.save(bytes(self.content)))
        except (OSError, ValueError, RuntimeError) as error:
            from ..log import log

            log.warning('Community result download failed: %s', error)
            self.note.setText('Download failed: ' + str(error))
        finally:
            self.reply = None
            reply.deleteLater()
            self.download_button.setEnabled(True)

    def closeEvent(self, event):
        if self.reply is not None:
            self.reply.abort()
        super().closeEvent(event)

    def received(self, data):
        self.data = data
        self.note.setText(f"{len(data):,} public results cached. Matching Steam games use them on the next scan. "
                          "Refine the search if more than 500 games match.")
        self.fill()
