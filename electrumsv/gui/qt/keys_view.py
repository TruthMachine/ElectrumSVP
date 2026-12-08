#!/usr/bin/env python
#
# Electrum - lightweight Bitcoin client
# Copyright (C) 2015 Thomas Voegtlin
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS
# BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN
# ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

# TODO(rt12): Type column icons are not horizontally centered.
#   - This is because the non-existent text (DisplayRole) is still the main focus. To fix this
#     requires perhaps using an item delegate and overriding the paint method to shift the icon
#     into the center.

import enum
from functools import partial
import json
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
import weakref
import webbrowser

from bitcoinx import Address

from PyQt5.QtCore import (QAbstractItemModel, QModelIndex, QVariant, Qt, QSortFilterProxyModel,
    QTimer, QSize)
from PyQt5.QtGui import QFont, QFontMetrics, QKeySequence, QPalette
from PyQt5.QtWidgets import QTableView, QAbstractItemView, QHeaderView, QMenu, QStyledItemDelegate, QStyleOptionViewItem


from electrumsv.i18n import _
from electrumsv.app_state import app_state
from electrumsv.bitcoin import compose_chain_string, scripthash_hex
from electrumsv.constants import DerivationType, IntFlag, ScriptType
from electrumsv.keystore import Hardware_KeyStore
from electrumsv.logs import logs
from electrumsv.networks import Net
from electrumsv.platform import platform
from electrumsv.util import profiler
from electrumsv.wallet import MultisigAccount, AbstractAccount, StandardAccount
from electrumsv.wallet_database.tables import (KeyInstanceRow, KeyInstanceFlag,
    TransactionDeltaKeySummaryRow)
from electrumsv import web

from .main_window import ElectrumWindow
from .util import read_QIcon, get_source_index, ColorScheme

from PyQt5.QtGui import QColor, QBrush

from electrumsv.verification_utils import (
    build_beef,
    build_beef_for_address,
    open_simple_verification_window,
)
from .theme import Theme, theme_from_config



QT_SORT_ROLE = Qt.UserRole+1
QT_FILTER_ROLE = Qt.UserRole+2

COLUMN_NAMES = [ _("Type"), _("State"), _('Key'), _('Script'), _('Destination'), _('Usages'),
    _('Balance'), '', _('Label') ]  

TYPE_COLUMN = 0
STATE_COLUMN = 1
KEY_COLUMN = 2
SCRIPT_COLUMN = 3
DESTINATION_COLUMN = 4  
USAGES_COLUMN = 5
BALANCE_COLUMN = 6
FIAT_BALANCE_COLUMN = 7
LABEL_COLUMN = 8



def electrumsv_to_bip44_path(e_path: str, account: AbstractAccount) -> str:
    """
    Convert an ElectrumSV internal key path to the full BIP32 path
    using the account's actual master derivation path.

    ElectrumSV internal format:
        1:1:m/0/132

    Example master derivation:
        m/47'/0'/0'

    Result:
        m/47'/0'/0'/0/132

    Branch 1 is marked as change.
    """
    try:
        parts = e_path.split(":")
        if len(parts) != 3:
            return e_path

        subpath = parts[2].lstrip("m/")
        branch, index = subpath.split("/")

        keystore = account.get_keystore()
        base_derivation = getattr(keystore, "derivation", None)

        if not base_derivation:
            return e_path

        bip_path = f"{base_derivation}/{branch}/{index}"

        if branch == "1":
            bip_path += " (change)"

        return bip_path

    except Exception:
        return e_path



class EventFlags(IntFlag):
    UNSET = 0 << 0
    KEY_ADDED = 1 << 0
    KEY_UPDATED = 1 << 1
    KEY_REMOVED = 1 << 2

    LABEL_UPDATE = 1 << 13
    FREEZE_UPDATE = 1 << 14


class ListActions(enum.IntEnum):
    RESET = 1
    RESET_BALANCES = 2
    RESET_FIAT_BALANCES = 3


class KeyFlags(IntFlag):
    UNSET = 0
    # State related.
    FROZEN = 1 << 16
    INACTIVE = 1 << 17


KeyLine = TransactionDeltaKeySummaryRow


def get_key_text(line: KeyLine) -> str:
    text = f"{line.keyinstance_id}:{line.masterkey_id}"
    derivation_text = "None"
    if line.derivation_type == DerivationType.BIP32_SUBPATH:
        derivation_data = json.loads(line.derivation_data)
        derivation_path = tuple(derivation_data["subpath"])
        derivation_text = compose_chain_string(derivation_path)
    return text +":"+ derivation_text


class _ItemModel(QAbstractItemModel):
    def __init__(self, parent: Any, column_names: List[str]) -> None:
        super().__init__(parent)

        self._view = parent
        self._logger = self._view._logger

        self._column_names = column_names
        self._account_id: Optional[int] = None

        self._receive_icon = read_QIcon("icons8-down-arrow-96")
        self._frozen_icon = read_QIcon("lockflake")
        self._frozen_keys: Set[int] = set()


    def set_column_names(self, column_names: List[str]) -> None:
        self._column_names = column_names[:]

    def set_column_name(self, column_index: int, column_name: str) -> None:
        self._column_names[column_index] = column_name

    def set_data(self, account_id: Optional[int], data: List[KeyLine]) -> None:
        self.beginResetModel()
        self._account_id = account_id
        self._data = data
        self.endResetModel()

    def _get_data_line(self, key_id: int) -> Optional[int]:
        # Get the offset of the line with the given transaction hash.
        for data_index, line in enumerate(self._data):
            if line.keyinstance_id == key_id:
                return data_index
        return None

    def _add_line(self, line: KeyLine) -> int:
        insert_row = len(self._data)

        # Signal the insertion of the new row.
        self.beginInsertRows(QModelIndex(), insert_row, insert_row)
        row_count = self.rowCount(QModelIndex())
        if insert_row == row_count:
            self._data.append(line)
        else:
            # Insert the data entries.
            self._data.insert(insert_row, line)
        self.endInsertRows()

        return insert_row

    def remove_row(self, row_index: int) -> KeyLine:
        line = self._data[row_index]

        self.beginRemoveRows(QModelIndex(), row_index, row_index)
        del self._data[row_index]
        self.endRemoveRows()

        return line

    def add_lines(self, lines: List[KeyLine]) -> None:
        if not lines:
            return

        first_row = len(self._data)
        last_row = first_row + len(lines) - 1

        self.beginInsertRows(QModelIndex(), first_row, last_row)
        self._data.extend(lines)
        self.endInsertRows()

    def add_line(self, line: KeyLine) -> None:
        self.add_lines([line])

        # If there are any other rows that need to be updated relating to the data in that
        # line, here is the place to do it.  Then signal what has changed.

    def invalidate_column(self, column_index: int) -> None:
        start_index = self.createIndex(0, column_index)
        row_count = self.rowCount(start_index)
        end_index = self.createIndex(row_count-1, column_index)
        self.dataChanged.emit(start_index, end_index)

    def invalidate_row(self, row_index: int) -> None:
        start_index = self.createIndex(row_index, 0)
        column_count = self.columnCount(start_index)
        end_index = self.createIndex(row_index, column_count-1)
        self.dataChanged.emit(start_index, end_index)

    # Overridden methods:

    def columnCount(self, model_index: QModelIndex) -> int:
        return len(self._column_names)

    def data(self, model_index: QModelIndex, role: int) -> Any:
        if self._view._account_id != self._account_id:
            return None

        row = model_index.row()
        column = model_index.column()

        if row >= len(self._data):
            return None
        if column >= len(self._column_names):
            return None

        if not model_index.isValid():
            return None

        line = self._data[row]
        account = self._view._account

        # -------------------------
        # SORT ROLE
        # -------------------------
        if role == QT_SORT_ROLE:
            if column == DESTINATION_COLUMN:
                return None
            if column == TYPE_COLUMN:
                return line.script_type
            elif column == STATE_COLUMN:
                return line.flags
            elif column == KEY_COLUMN:
                return get_key_text(line)
            elif column == SCRIPT_COLUMN:
                return ScriptType(line.script_type).name
            elif column == LABEL_COLUMN:
                return account.get_keyinstance_label(line.keyinstance_id)
            elif column == USAGES_COLUMN:
                return line.match_count
            elif column in (BALANCE_COLUMN, FIAT_BALANCE_COLUMN):
                if column == BALANCE_COLUMN:
                    return line.total_value
                else:
                    fx = app_state.fx
                    rate = fx.exchange_rate()
                    return fx.value_str(line.total_value, rate)

        # -------------------------
        # FILTER ROLE
        # -------------------------
        if role == QT_FILTER_ROLE:
            if column == KEY_COLUMN:
                return line

        # -------------------------
        # DECORATION ROLE
        # -------------------------
        if role == Qt.DecorationRole:
            if column == TYPE_COLUMN:
                return self._receive_icon
            elif column == STATE_COLUMN and account.is_frozen_key(line.keyinstance_id):
                return self._frozen_icon.pixmap(QSize(20, 20))

        # -------------------------
        # DISPLAY ROLE
        # -------------------------
        if role == Qt.DisplayRole:

            if column == TYPE_COLUMN:
                return None

            elif column == STATE_COLUMN:
                state_text = ""
                if line.flags & KeyInstanceFlag.ALLOCATED_MASK:
                    state_text += "A"
                if line.flags & KeyInstanceFlag.IS_PAYMENT_REQUEST:
                    state_text += "R"
                if line.flags & KeyInstanceFlag.IS_INVOICE:
                    state_text += "I"
                #if account.is_frozen_key(line.keyinstance_id):
                    #state_text += "🔒❄"
                return state_text or None

            elif column == KEY_COLUMN:
                return electrumsv_to_bip44_path(get_key_text(line), account)

            elif column == SCRIPT_COLUMN:
                return ScriptType(line.script_type).name

            elif column == LABEL_COLUMN:
                return account.get_keyinstance_label(line.keyinstance_id)

            elif column == USAGES_COLUMN:
                return line.match_count

            elif column == BALANCE_COLUMN:
                return app_state.format_amount(line.total_value, whitespaces=True)

            elif column == FIAT_BALANCE_COLUMN:
                fx = app_state.fx
                rate = fx.exchange_rate()
                return fx.value_str(line.total_value, rate)

            elif column == DESTINATION_COLUMN:
                # -------------------------
                # FIXED: NO DUPLICATE PREFIX
                # -------------------------
                from electrumsv.bitcoin import script_template_to_string

                for script_type in account.get_enabled_script_types():
                    template = account.get_script_template_for_id(
                        line.keyinstance_id, script_type
                    )
                    if not template:
                        continue

                    try:
                        text = script_template_to_string(template)

                        if not text:
                            return None

                        # optional shortening for UI readability
                        if len(text) > 90:
                            text = f"{text[:45]}...{text[-30:]}"

                        return text

                    except Exception:
                        try:
                            raw = template.to_script().to_hex()
                            if len(raw) > 90:
                                raw = f"{raw[:45]}...{raw[-30:]}"
                            return raw
                        except Exception:
                            return "<?>"

                return None

        # -------------------------
        # FONT ROLE
        # -------------------------
        if role == Qt.FontRole:
            return None

        # -------------------------
        # ALIGNMENT ROLE
        # -------------------------
        if role == Qt.TextAlignmentRole:
            if column in (TYPE_COLUMN, STATE_COLUMN):
                return Qt.AlignCenter
            if column in (BALANCE_COLUMN, FIAT_BALANCE_COLUMN, USAGES_COLUMN):
                return Qt.AlignLeft | Qt.AlignVCenter
            return Qt.AlignVCenter

        # -------------------------
        # TOOLTIP ROLE
        # -------------------------
        if role == Qt.ToolTipRole:
            if column == TYPE_COLUMN:
                return _("Key")
            elif column == STATE_COLUMN:
                if line.flags & KeyInstanceFlag.ALLOCATED_MASK:
                    return _("This is an allocated address")
                elif not line.flags & KeyInstanceFlag.IS_ACTIVE:
                    return _("This is an inactive address")
            elif column == KEY_COLUMN:
                return account.get_derivation_path_text(line.keyinstance_id)

        # -------------------------
        # EDIT ROLE
        # -------------------------
        if role == Qt.EditRole:
            if column == LABEL_COLUMN:
                return account.get_keyinstance_label(line.keyinstance_id)

            elif column == DESTINATION_COLUMN:
                from electrumsv.bitcoin import script_template_to_string

                for script_type in account.get_enabled_script_types():
                    template = account.get_script_template_for_id(
                        line.keyinstance_id, script_type
                    )
                    if template:
                        try:
                            return script_template_to_string(template)
                        except Exception:
                            return str(template)

                return None

        return None





    def flags(self, model_index: QModelIndex) -> int:
        if model_index.isValid():
            column = model_index.column()
            flags = super().flags(model_index)
            if column == LABEL_COLUMN:
                flags |= Qt.ItemIsEditable
            return flags
        return Qt.ItemIsEnabled

    def headerData(self, section: int, orientation: int, role: int) -> Any:
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            if section < len(self._column_names):
                return self._column_names[section]

    def index(self, row_index: int, column_index: int, parent: Any) -> QModelIndex:
        if self.hasIndex(row_index, column_index, parent):
            return self.createIndex(row_index, column_index)
        return QModelIndex()

    def parent(self, model_index: QModelIndex) -> QModelIndex:
        return QModelIndex()

    def rowCount(self, model_index: QModelIndex) -> int:
        return len(self._data)

    def setData(self, model_index: QModelIndex, value: QVariant, role: int) -> bool:
        if model_index.isValid() and role == Qt.EditRole:
            row = model_index.row()
            line = self._data[row]
            if model_index.column() == LABEL_COLUMN:
                self._view._account.set_keyinstance_label(line.keyinstance_id, value)
            self.dataChanged.emit(model_index, model_index)
            return True
        return False


class MatchType(enum.IntEnum):
    UNKNOWN = -1
    TEXT = 0
    ADDRESS = 1


class _SortFilterProxyModel(QSortFilterProxyModel):
    _filter_type: MatchType = MatchType.UNKNOWN
    _filter_match: Optional[Union[str, Address]] = None
    _account: Optional[AbstractAccount] = None

    def set_account(self, account: AbstractAccount) -> None:
        self._account = account

    def set_filter_match(self, text: Optional[str]) -> None:
        self._filter_type = MatchType.UNKNOWN

        if text is not None:
            try:
                address = Address.from_string(text, Net.COIN)
            except ValueError:
                pass
            else:
                self._filter_type = MatchType.ADDRESS
                self._filter_match = address

            if self._filter_type == MatchType.UNKNOWN:
                self._filter_type = MatchType.TEXT
                self._filter_match = text.lower()
        else:
            self._filter_match = None
        self.invalidateFilter()


    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        source_model = self.sourceModel()
        sort_role = self.sortRole()

        value_left = source_model.data(left, sort_role)
        value_right = source_model.data(right, sort_role)

        if value_left is None and value_right is None:
            return False
        if value_left is None:
            return True
        if value_right is None:
            return False

        return value_left < value_right



    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        match = self._filter_match
        if match is None:
            return True

        source_model = self.sourceModel()
        if self._filter_type == MatchType.TEXT:
            for column in (KEY_COLUMN, LABEL_COLUMN, SCRIPT_COLUMN):
                column_index = source_model.index(source_row, column, source_parent)
                cell_data = source_model.data(column_index, Qt.DisplayRole)
                # In rare occasions the filter may get a None result for cell data.
                if cell_data and match in cell_data.lower():
                    return True
        elif self._filter_type == MatchType.ADDRESS and self._account is not None:
            column_index = source_model.index(source_row, KEY_COLUMN, source_parent)
            line: KeyLine = source_model.data(column_index, QT_FILTER_ROLE)
            account = self._account
            for script_type in account.get_enabled_script_types():
                template = account.get_script_template_for_id(line.keyinstance_id, script_type)
                if match == template:
                    return True
        return False

class FrozenRowDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super().__init__(parent)

    def paint(self, painter, option, index):
        super().paint(painter, option, index)

        source_index = get_source_index(index, _ItemModel)

        if source_index.isValid():
            model = source_index.model()
            line = model._data[source_index.row()]
            account = model._view._account

            if account is not None and account.is_frozen_key(line.keyinstance_id):
                painter.save()

                theme = theme_from_config(app_state.config)

                if theme in (Theme.ORANGE, Theme.PINK):
                    orange = QColor(45, 45, 45)
                    orange.setAlpha(130)
                else:
                    orange = ColorScheme.ORANGE.as_color(True)
                    orange.setAlpha(80)

                painter.fillRect(option.rect, orange)

                painter.restore()

class KeyView(QTableView):
    def __init__(self, main_window: ElectrumWindow) -> None:
        super().__init__(main_window)
        self._logger = logs.get_logger("key-view")

        self._main_window = weakref.proxy(main_window)
        self._account: Optional[AbstractAccount] = None
        self._account_id: Optional[int] = None

        self._update_lock = threading.Lock()

        self._headers = COLUMN_NAMES

        self.verticalHeader().setVisible(False)
        self.setAlternatingRowColors(True)

        self._pending_state: Dict[int, EventFlags] = {}
        self._pending_actions = set([ ListActions.RESET ])
        self._main_window.keys_created_signal.connect(self._on_keys_created)
        self._main_window.keys_updated_signal.connect(self._on_keys_updated)
        self._main_window.account_change_signal.connect(self._on_account_change)

        model = _ItemModel(self, self._headers)
        model.set_data(self._account_id, [])
        self._base_model = model

        # If the underlying model changes, observe it in the sort.
        self._proxy_model = proxy_model = _SortFilterProxyModel()
        proxy_model.setDynamicSortFilter(True)
        proxy_model.setSortRole(QT_SORT_ROLE)
        proxy_model.setSourceModel(model)
        self.setModel(proxy_model)
        self.setItemDelegate(FrozenRowDelegate(self))

        fx = app_state.fx
        self._set_fiat_columns_enabled(fx and fx.get_fiat_address_config())

        # Sort by type then by index, by making sure the initial sort is our type column.
        self.sortByColumn(BALANCE_COLUMN, Qt.DescendingOrder)
        self.setSortingEnabled(True)

        self._frozen_keys = set()

        defaultFontMetrics = QFontMetrics(app_state.app.font())
        def fw(s: str) -> int:
            return defaultFontMetrics.boundingRect(s).width() + 10

        self._monospace_font = QFont(platform.monospace_font)
        monospaceFontMetrics = QFontMetrics(self._monospace_font)
        def mw(s: str) -> int:
            return monospaceFontMetrics.boundingRect(s).width() + 10

        # We set the columm widths so that rendering is instant rather than taking a second or two
        # because ResizeToContents does not scale for thousands of rows.
        horizontalHeader = self.horizontalHeader()
        horizontalHeader.setMinimumSectionSize(20)
        horizontalHeader.resizeSection(TYPE_COLUMN, fw(COLUMN_NAMES[TYPE_COLUMN]))
        horizontalHeader.resizeSection(STATE_COLUMN, fw(COLUMN_NAMES[STATE_COLUMN]))
        horizontalHeader.resizeSection(KEY_COLUMN, fw("142:01:m/00/132"))
        horizontalHeader.resizeSection(SCRIPT_COLUMN, fw("MULTISIG"))
        horizontalHeader.resizeSection(LABEL_COLUMN, fw("Label"))  # initial width
        horizontalHeader.setSectionResizeMode(LABEL_COLUMN, QHeaderView.Stretch)  # allow stretching
        horizontalHeader.resizeSection(USAGES_COLUMN, fw(COLUMN_NAMES[USAGES_COLUMN]))
        balance_width = mw(app_state.format_amount(1.2, whitespaces=True))
        #horizontalHeader.resizeSection(BALANCE_COLUMN, balance_width)
        horizontalHeader.resizeSection(BALANCE_COLUMN, fw("0000.00000000")) 
        horizontalHeader.resizeSection(DESTINATION_COLUMN, fw("1234exampleaddress1234567890xxxxxxxxx"))

        verticalHeader = self.verticalHeader()
        verticalHeader.setSectionResizeMode(QHeaderView.Fixed)
        # This value will get pushed out if the contents are larger, so it does not have to be
        # correct, it just has to be minimal.
        lineHeight = defaultFontMetrics.height()
        verticalHeader.setDefaultSectionSize(lineHeight)

        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        # New selections clear existing selections, unless the user holds down control.
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)

        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._event_create_menu)

        app_state.app.base_unit_changed.connect(self._on_balance_display_change)
        app_state.app.fiat_balance_changed.connect(self._on_fiat_balance_display_change)
        app_state.app.fiat_ccy_changed.connect(self._on_fiat_balance_display_change)
        app_state.app.labels_changed_signal.connect(self.update_labels)
        app_state.app.num_zeros_changed.connect(self._on_balance_display_change)

        self.setEditTriggers(QAbstractItemView.DoubleClicked)
        self.doubleClicked.connect(self._event_double_clicked)

        self._last_not_synced = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(False)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_update_check)
        # Hide type column
        self.setColumnHidden(TYPE_COLUMN, True)

    def clean_up(self) -> None:
        self._timer.stop()

    def filter(self, text: Optional[str]) -> None:
        self._proxy_model.set_filter_match(text)

    def reset_table(self) -> None:
        with self._update_lock:
            self._pending_state.clear()
            self._pending_actions = set([ ListActions.RESET ])

    def _on_account_change(self, new_account_id: int, new_account: AbstractAccount) -> None:
        with self._update_lock:
            self._pending_state.clear()
            self._pending_actions = set([ ListActions.RESET ])

            old_account_id = self._account_id
            self._account_id = new_account_id
            self._account = new_account

            self._logger = logs.get_logger(
                f"key-view[{new_account.get_wallet().name()}/{new_account_id}]")

            if old_account_id is None:
                self._timer.start()
            self._proxy_model.set_account(self._account)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.Copy):
            selected_indexes = self.selectedIndexes()
            if len(selected_indexes):
                # This is an index on the sort/filter model, translate it to the base model.
                selected = {}
                for selected_index in selected_indexes:
                    base_index = get_source_index(selected_index, _ItemModel)
                    row = base_index.row()
                    # We get an index for each selected cell, not just one per row.
                    if row not in selected:
                        selected[row] = self._data[row]

                # The imported address wallet splits on any type of whitespace and strips excess.
                text = "\n".join(get_key_text(line) for line in selected.values())
                self._main_window.app.clipboard().setText(text)
        else:
            super().keyPressEvent(event)

    def _on_update_check(self) -> None:
        # Monitor synchronization even when there are no pending table updates.
        if self._main_window.network:
            if not self._main_window._wallet.is_synchronized():
                self._last_not_synced = time.time()
                return

            # Wait until synchronization has remained complete for 12 seconds.
            if self._last_not_synced:
                if (time.time() - self._last_not_synced) < 12.0:
                    return

                # Synchronization has remained complete for 12 seconds.
                self._last_not_synced = 0

                # Queue one complete table refresh.
                with self._update_lock:
                    self._pending_actions.add(ListActions.RESET)

        # No pending updates? Nothing else to do.
        if not self._have_pending_updates():
            return

        with self._update_lock:
            pending_actions = self._pending_actions
            pending_state = self._pending_state
            self._pending_actions = set()
            self._pending_state = {}

        self._dispatch_updates(pending_actions, pending_state)


    def _have_pending_updates(self) -> bool:
        return bool(self._pending_actions) or bool(self._pending_state)

    # def _dispatch_updates(self, pending_actions: Set[ListActions],
    #         pending_state: Dict[int, Tuple[KeyInstanceRow, EventFlags]]) -> None:
    #     import cProfile, pstats, io
    #     from pstats import SortKey
    #     pr = cProfile.Profile()
    #     pr.enable()
    #     self._dispatch_updates2(pending_actions, pending_state)
    #     pr.disable()
    #     s = io.StringIO()
    #     sortby = SortKey.CUMULATIVE
    #     ps = pstats.Stats(pr, stream=s).sort_stats(sortby)
    #     ps.print_stats()
    #     print(s.getvalue())

    @profiler
    def _dispatch_updates(self, pending_actions: Set[ListActions],
            pending_state: Dict[int, EventFlags]) -> None:
        account_id = self._account_id
        account = self._main_window._wallet.get_account(account_id)

        if ListActions.RESET in pending_actions:
            self._logger.debug("_on_update_check reset")

            self._data = account.keys.get_key_summaries()
            self._base_model.set_data(account_id, self._data)
            return

        additions = []
        updates = []
        removals = []
        for key_id, flags in pending_state.items():
            if flags & EventFlags.KEY_ADDED:
                additions.append(key_id)
            elif flags & EventFlags.KEY_UPDATED:
                updates.append(key_id)
            elif flags & EventFlags.KEY_REMOVED:
                removals.append(key_id)

        # self._logger.debug("_on_update_check actions=%s adds=%d updates=%d removals=%d",
        #     pending_actions, len(additions), len(updates), len(removals))

        self._remove_keys(removals)
        self._add_keys(account, additions, pending_state)
        self._update_keys(account, updates, pending_state)

        for action in pending_actions:
            if action == ListActions.RESET_BALANCES:
                self._base_model.invalidate_column(BALANCE_COLUMN)
            elif action == ListActions.RESET_FIAT_BALANCES:
                fx = app_state.fx
                flag = fx and fx.get_fiat_address_config()
                # This will show or hide the relevant columns as applicable.
                self._set_fiat_columns_enabled(flag)
                # This will notify the model that the relevant cells are changed.
                self._base_model.invalidate_column(FIAT_BALANCE_COLUMN)
            else:
                self._logger.error("_on_update_check action %s not applied", action)


    def _validate_account_event(self, account_id: int) -> bool:
        return account_id == self._account_id

    def _validate_application_event(self, wallet_path: str, account_id: int) -> bool:
        if wallet_path == self._main_window._wallet.get_storage_path():
            return self._validate_account_event(account_id)
        return False

    def _on_keys_created(self, account_id: int, keys: Iterable[KeyInstanceRow]) -> None:
        if not self._validate_account_event(account_id):
            return

        flags = EventFlags.KEY_ADDED
        for key in keys:
            self._pending_state[key.keyinstance_id] = flags

    def _on_keys_updated(self, account_id: int, keys: Iterable[KeyInstanceRow]) -> None:
        if not self._validate_account_event(account_id):
            return

        new_flags = EventFlags.KEY_UPDATED
        for key in keys:
            flags = self._pending_state.get(key.keyinstance_id, EventFlags.UNSET)
            self._pending_state[key.keyinstance_id] = flags | new_flags

    def _add_keys(self, account: AbstractAccount, key_ids: List[int],
            state: Dict[int, EventFlags]) -> None:
        if not key_ids:
            return

        lines = account.keys.get_key_summaries(key_ids)
        self._base_model.add_lines(lines)


    def _update_keys(self, account: AbstractAccount, key_ids: List[int],
            state: Dict[int, EventFlags]) -> None:
        self._logger.debug("_update_keys %r", key_ids)

        if not key_ids:
            return

        covered_key_ids = set(key_ids)
        matched_key_ids = set()

        new_line_map = {
            line.keyinstance_id: line
            for line in account.keys.get_key_summaries(key_ids)
        }

        changed_rows = []

        for row_index, line in enumerate(self._data):
            if line.keyinstance_id in covered_key_ids:
                matched_key_ids.add(line.keyinstance_id)

                if line.keyinstance_id not in new_line_map:
                    self._logger.error(
                        "_update_keys premature for %d", line.keyinstance_id
                    )
                    continue

                self._data[row_index] = new_line_map[line.keyinstance_id]
                changed_rows.append(row_index)

        # Notify Qt once for each contiguous range of changed rows.
        if changed_rows:
            first = previous = changed_rows[0]
            last_column = self._base_model.columnCount(QModelIndex()) - 1

            for row_index in changed_rows[1:]:
                if row_index == previous + 1:
                    previous = row_index
                    continue

                self._base_model.dataChanged.emit(
                    self._base_model.index(first, 0, QModelIndex()),
                    self._base_model.index(previous, last_column, QModelIndex())
                )

                first = previous = row_index

            self._base_model.dataChanged.emit(
                self._base_model.index(first, 0, QModelIndex()),
                self._base_model.index(previous, last_column, QModelIndex())
            )

        unmatched_key_ids = covered_key_ids - matched_key_ids
        if unmatched_key_ids:
            self._logger.debug("_update_keys missing entries %r", unmatched_key_ids)

    def _remove_keys(self, key_ids: List[int]) -> None:
        if not key_ids:
            return

        covered_key_ids = set(key_ids)
        matched_key_ids = set()

        indexes = [
            i for i, line in enumerate(self._data)
            if line.keyinstance_id in covered_key_ids
        ]

        if not indexes:
            self._logger.debug("_remove_keys missing entries %r", covered_key_ids)
            return

        # Remove contiguous ranges from bottom to top.
        ranges = []
        start = previous = indexes[-1]

        for index in reversed(indexes[:-1]):
            if index == previous - 1:
                start = index
            else:
                ranges.append((start, previous))
                start = previous = index
            previous = index

        ranges.append((start, previous))

        for first, last in ranges:
            matched_key_ids.update(
                line.keyinstance_id for line in self._data[first:last + 1]
            )

            self._base_model.beginRemoveRows(QModelIndex(), first, last)
            del self._data[first:last + 1]
            self._base_model.endRemoveRows()

        unmatched_key_ids = covered_key_ids - matched_key_ids
        if unmatched_key_ids:
            self._logger.debug("_remove_keys missing entries %r", unmatched_key_ids)

    # Called by the wallet window.
    def update_keys(self, keys: List[KeyInstanceRow]) -> None:
        with self._update_lock:
            for key in keys:
                flags = self._pending_state.get(key.keyinstance_id, EventFlags.UNSET)
                self._pending_state[key.keyinstance_id] = flags | EventFlags.KEY_UPDATED

    # Called by the wallet window.
    def remove_keys(self, keys: List[KeyInstanceRow]) -> None:
        with self._update_lock:
            for key in keys:
                flags = self._pending_state.get(key.keyinstance_id, EventFlags.UNSET)
                self._pending_state[key.keyinstance_id] = flags | EventFlags.KEY_REMOVED

        # Called by the wallet window.
    def update_frozen_keys(self, key_ids: list[int], freeze: bool) -> None:
        """
        Update frozen keys set for logic purposes (Coins tab),
        but do NOT trigger visual highlight in Keys tab.
        """
        proxy_model = self.model()  # QSortFilterProxyModel
        source_model = proxy_model.sourceModel()

        # Update frozen keys set for internal logic
        if freeze:
            source_model._frozen_keys.update(key_ids)
        else:
            source_model._frozen_keys.difference_update(key_ids)



    # The user has toggled the preferences setting.
    def _on_balance_display_change(self) -> None:
        with self._update_lock:
            self._pending_actions.add(ListActions.RESET_BALANCES)

    # The user has toggled the preferences setting.
    def _on_fiat_balance_display_change(self) -> None:
        with self._update_lock:
            self._pending_actions.add(ListActions.RESET_FIAT_BALANCES)

    # The user has edited a label either here, or in some other wallet location.
    def update_labels(self, wallet_path: str, account_id: int, key_updates: Set[int]) -> None:
        if not self._validate_application_event(wallet_path, account_id):
            return

        with self._update_lock:
            new_flags = EventFlags.KEY_UPDATED | EventFlags.LABEL_UPDATE

            for line in self._data:
                if line.keyinstance_id in key_updates:
                    flags = self._pending_state.get(line.keyinstance_id, EventFlags.UNSET)
                    self._pending_state[line.keyinstance_id] = flags | new_flags

    def _match_key_ids(self, key_ids: List[int]) -> List[Tuple[int, KeyLine]]:
        matches = []
        for row_index, line in enumerate(self._data):
            if line.keyinstance_id in key_ids:
                matches.append((row_index, line))
                if len(matches) == len(key_ids):
                    break
        return matches

    def _set_fiat_columns_enabled(self, flag: bool) -> None:
        self._fiat_history_enabled = flag

        if flag:
            fx = app_state.fx
            self._base_model.set_column_name(FIAT_BALANCE_COLUMN, f"{fx.ccy} {_('Balance')}")

        self.setColumnHidden(FIAT_BALANCE_COLUMN, not flag)

    def _event_double_clicked(self, model_index: QModelIndex) -> None:
        base_index = get_source_index(model_index, _ItemModel)
        column = base_index.column()
        if column == LABEL_COLUMN:
            self.edit(model_index)
        else:
            line = self._data[base_index.row()]
            self._main_window.show_key(self._account, line.keyinstance_id)


    def _unfreeze_all_addresses(self) -> None:
        if self._account is None:
            return

        frozen_key_ids = []

        for line in self._data:
            if self._account.is_frozen_key(line.keyinstance_id):
                frozen_key_ids.append(line.keyinstance_id)

        if frozen_key_ids:
            self._account.set_frozen_key_state(
                frozen_key_ids,
                False
            )


    def _copy_selected_destinations(self) -> None:
        """Copy all selected destinations to the clipboard, one per line."""
        destinations = []
        selected_rows = set()

        for selected_index in self.selectedIndexes():
            base_index = get_source_index(selected_index, _ItemModel)
            row = base_index.row()

            if row in selected_rows:
                continue

            selected_rows.add(row)

            destination_index = self._base_model.index(
                row,
                DESTINATION_COLUMN,
                QModelIndex()
            )

            destination = self._base_model.data(
                destination_index,
                Qt.EditRole
            )

            if destination:
                destination = str(destination).strip()
                if destination:
                    destinations.append(destination)

        if destinations:
            self._main_window.app.clipboard().setText(
                "\n".join(destinations)
            )


    def _copy_selected_rows(self) -> None:
        """Copy all visible information from the selected rows."""
        selected_rows = set()

        for selected_index in self.selectedIndexes():
            selected_rows.add(selected_index.row())

        if not selected_rows:
            return

        lines = []

        # Use the visible column order.
        for proxy_row in sorted(selected_rows):
            row_values = []

            for proxy_column in range(self.model().columnCount()):
                if self.isColumnHidden(proxy_column):
                    continue

                proxy_index = self.model().index(proxy_row, proxy_column)

                value = self.model().data(
                    proxy_index,
                    Qt.DisplayRole
                )

                if value is None:
                    value = ""

                row_values.append(str(value))

            lines.append("\t".join(row_values))

        if lines:
            self._main_window.app.clipboard().setText(
                "\n".join(lines)
            )




    def _show_hardware_address(self, key_id):
        from .hardware import run_device_operation
        from electrumsv.exceptions import UserCancelled
        try:
            run_device_operation(self._main_window, lambda:
                app_state.device_manager.hardware.display_address(self._account, key_id))
        except UserCancelled:
            pass
        except Exception as exc:
            self._main_window.show_error(str(exc))

    def _event_create_menu(self, position):
        menu = QMenu()

        selected_indexes = self.selectedIndexes()

        if selected_indexes:
            menu.addAction(
                _("Copy Selected Rows"),
                self._copy_selected_rows
            )

            menu.addSeparator()

        # What the user clicked on
        menu_index = self.indexAt(position)
        menu_source_index = get_source_index(menu_index, _ItemModel)

        column_title: Optional[str] = None
        if menu_source_index.row() != -1:
            menu_line = self._data[menu_source_index.row()]
            menu_column = menu_source_index.column()
            column_title = self._headers[menu_column]

            # ----------------------------
            # FIXED COPY LOGIC (WORKS FOR DESTINATION)
            # ----------------------------
            if menu_column == KEY_COLUMN:
                copy_text = get_key_text(menu_line)

            elif menu_column == DESTINATION_COLUMN:
                # Use EditRole to get FULL script (not truncated display)
                copy_text = menu_source_index.model().data(
                    menu_source_index, Qt.EditRole
                )

                if not copy_text:
                    # fallback to display role
                    copy_text = menu_source_index.model().data(
                        menu_source_index, Qt.DisplayRole
                    )

                if copy_text:
                    copy_text = str(copy_text).strip()

            else:
                copy_text = str(
                    menu_source_index.model().data(
                        menu_source_index, Qt.DisplayRole
                    )
                ).strip()

            if copy_text:
                menu.addAction(
                    _("Copy {}").format(column_title),
                    lambda text=copy_text: self._main_window.app.clipboard().setText(text)
                )

        # ----------------------------
        # ROW SELECTION
        # ----------------------------
        selected_indexes = self.selectedIndexes()
        if selected_indexes:
            selected = []
            for selected_index in selected_indexes:
                base_index = get_source_index(selected_index, _ItemModel)
                row = base_index.row()
                column = base_index.column()
                line = self._data[row]
                selected.append((row, column, line, selected_index, base_index))

            is_multisig = isinstance(self._account, MultisigAccount)
            rows = set(v[0] for v in selected)
            multi_select = len(rows) > 1

            if multi_select:
                menu.addAction(
                    _("Copy Selected Destinations"),
                    self._copy_selected_destinations
                )


            if not multi_select:
                row, column, line, selected_index, base_index = selected[0]
                key_id = line.keyinstance_id

                # Standard actions
                menu.addAction(
                    _('Details'),
                    lambda key_id=key_id: self._main_window.show_key(self._account, key_id)
                )

                label_proxy_index = selected_index.sibling(selected_index.row(), LABEL_COLUMN)
                menu.addAction(
                    _("Edit Label"),
                    lambda idx=label_proxy_index: self.edit(idx)
                )

                menu.addAction(
                    _("Request payment"),
                    lambda key_id=key_id: self._main_window._receive_view.receive_at_id(key_id)
                )

                if self._account.can_export():
                    menu.addAction(
                        _("Private key"),
                        lambda key_id=key_id: self._main_window.show_private_key(self._account, key_id)
                    )

                if not is_multisig and not self._account.is_watching_only():
                    menu.addAction(
                        _("Sign/verify message"),
                        lambda key_id=key_id: self._main_window.sign_verify_message(self._account, key_id)
                    )
                    if not any(hasattr(store, 'hw_type') for store in self._account.get_keystores()):
                        menu.addAction(
                            _("Encrypt/decrypt message"),
                            lambda key_id=key_id: self._main_window.encrypt_message(self._account, key_id)
                        )

                if app_state.device_manager.hardware.can_display_address(self._account):
                    menu.addAction(_('Show address on device'),
                        lambda: self._show_hardware_address(key_id))

                # ----------------------------
                # BREAD VERIFY (UNCHANGED)
                # ----------------------------
                try:
                    from electrumsv.bitcoin import script_template_to_string

                    address = None

                    for script_type in self._account.get_enabled_script_types():
                        tmpl = self._account.get_script_template_for_id(key_id, script_type)
                        if tmpl:
                            try:
                                text = script_template_to_string(tmpl)
                                if text and not text.startswith("bitcoin-script:"):
                                    address = text
                                    break
                            except Exception:
                                pass

                    if address is None:
                        keyinstance = self._account.get_keyinstance(key_id)
                        if hasattr(keyinstance, "address") and keyinstance.address:
                            address = keyinstance.address

                    if address:
                        menu.addAction(
                            _("Simple Verify (BREAD)"),
                            lambda addr=address: open_simple_verification_window(
                                self._main_window,
                                self._account,
                                address=addr
                            )
                        )
                    else:
                        self._logger.warning(
                            "BREAD action skipped: no address for key_id %s", key_id
                        )

                except Exception as e:
                    self._logger.warning("BREAD action failed: %s", e)

            # Freeze / Unfreeze
            key_ids = [line.keyinstance_id for (_, _, line, _, _) in selected]
            any_frozen = any(self._account.is_frozen_key(kid) for kid in key_ids)
            all_frozen = all(self._account.is_frozen_key(kid) for kid in key_ids)

            if not all_frozen:
                menu.addAction(
                    _("Freeze Address"),
                    lambda key_ids=key_ids: self._account.set_frozen_key_state(key_ids, True)
                )

            if any_frozen:
                menu.addAction(
                    _("Unfreeze Address"),
                    lambda key_ids=key_ids: self._account.set_frozen_key_state(key_ids, False)
                )

            coins = self._account.get_spendable_coins(
                domain=key_ids,
                config=self._main_window.config
            )
            if coins:
                menu.addAction(
                    _("Spend from"),
                    partial(self._main_window.spend_coins, coins)
                )

        # Provide "Unfreeze All Addresses" only when there are frozen addresses.
        if self._account is not None:
            frozen_key_ids = [
                line.keyinstance_id
                for line in self._data
                if self._account.is_frozen_key(line.keyinstance_id)
            ]

            if frozen_key_ids:
                if not menu.isEmpty():
                    menu.addSeparator()

                menu.addAction(
                    _("Unfreeze All Addresses"),
                    self._unfreeze_all_addresses
                )


        menu.exec_(self.viewport().mapToGlobal(position))


