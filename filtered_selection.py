"""Основная логика плагина «Filtered selection».

Содержит класс :class:`FilteredSelectionPlugin`, который создаёт панель
инструментов с четырьмя кнопками, загружает иконки из папки плагина
(с откатом на программно нарисованные) и выполняет фильтрацию/снятие
фильтрации векторных слоёв по выделенным объектам.

Плагин добавляет на панель инструментов четыре кнопки для фильтрации
векторных слоёв по выделенным объектам:

    1. Отобразить выделенные объекты (активный слой).
    2. Отобразить выделенные объекты во всех слоях.
    3. Снять фильтр слоя (активный слой).
    4. Снять фильтр во всех слоях.

Фильтр хранится в ``subsetString`` слоя в виде читаемого блока
с маркером ``-- user selection``, что позволяет накапливать условия
и безопасно снимать только пользовательскую часть фильтра.

При загрузке плагина QGIS вызывает :func:`classFactory`, которая
возвращает экземпляр :class:`FilteredSelectionPlugin`.
"""

import os
import re

from qgis.core import QgsProject, QgsVectorLayer, QgsFeatureRequest
from qgis.PyQt.QtWidgets import QAction, QToolBar, QMessageBox
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtCore import QVariant


MARKER = "-- user selection"

PRIORITY_NAMES = ["fid", "id", "gid", "objectid", "ogc_fid", "pk", "guid", "uuid", "uid"]


# ============================================================
# Пути к иконкам
# ============================================================
try:
    PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
except NameError:
    # Запуск через exec() или из консоли — __file__ не определён.
    # Путь задаётся явно; при необходимости поправьте под себя.
    PLUGIN_DIR = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")),
        r"QGIS\QGIS3\profiles\default\python\plugins\filtered_selection",
    )

ICON_DIRS = [
    PLUGIN_DIR,
    os.path.join(PLUGIN_DIR, "icons"),
]

ICON_FILES = {
    "layer":     "stDisplaySelectedObjects.svg",
    "layers":    "stDisplaySelectedObjectsAll.svg",
    "clear":     "stRemoveLayerFilter.svg",
    "clear_all": "stRemoveLayerAllFilters.svg",
}


def _find_icon_file(filename):
    """Ищет файл иконки в папках плагина.

    Args:
        filename (str): Имя файла иконки.

    Returns:
        str | None: Полный путь к файлу или ``None``.
    """
    for d in ICON_DIRS:
        path = os.path.join(d, filename)
        if os.path.isfile(path):
            return path
    return None


def load_icon(kind):
    """Загружает иконку из файла в папке плагина.

    Args:
        kind (str): Тип иконки — ``"layer"``, ``"layers"``,
            ``"clear"``, ``"clear_all"``.

    Returns:
        QIcon: Иконка из файла или пустая ``QIcon``.
    """
    filename = ICON_FILES.get(kind)
    if not filename:
        return QIcon()
    path = _find_icon_file(filename)
    if path:
        icon = QIcon(path)
        if not icon.isNull():
            return icon
    return QIcon()


# ============================================================
# Определение поля ID
# ============================================================
def detect_id_field(layer):
    """Автоматически определяет наиболее подходящее поле идентификации.

    Args:
        layer (QgsVectorLayer): Векторный слой.

    Returns:
        str | None: Имя выбранного поля или ``None``.
    """
    fields = layer.fields()
    pk_idx = layer.primaryKeyAttributes()
    if pk_idx:
        return fields[pk_idx[0]].name()
    try:
        for idx, field in enumerate(fields):
            if layer.dataProvider().fieldIsUnique(idx):
                return field.name()
    except Exception:
        pass
    lower_map = {f.name().lower(): f.name() for f in fields}
    for name in PRIORITY_NAMES:
        if name in lower_map:
            return lower_map[name]
    total = layer.featureCount()
    check_limit = min(total, 5000) if total > 0 else 5000
    candidates_int, candidates_str = [], []
    for field in fields:
        ftype = field.type()
        if ftype in (QVariant.Int, QVariant.LongLong):
            candidates_int.append(field.name())
        elif ftype == QVariant.String:
            candidates_str.append(field.name())

    def is_unique(field_name):
        idx = fields.indexFromName(field_name)
        values, count, nulls = set(), 0, 0
        for feat in layer.getFeatures():
            val = feat[idx]
            if val is None or val == "":
                nulls += 1
            else:
                values.add(val)
            count += 1
            if count >= check_limit:
                break
        return nulls == 0 and len(values) == count and count > 0

    for name in candidates_int:
        if is_unique(name):
            return name
    for name in candidates_str:
        if is_unique(name):
            return name
    if candidates_int:
        return candidates_int[0]
    return None


# ============================================================
# Работа с фильтром
# ============================================================
def build_condition(selected_values, id_field, field_type):
    """Строит SQL-условие ``IN (...)`` по значениям выделенных объектов.

    Args:
        selected_values (list): Значения поля у выделенных объектов.
        id_field (str): Имя поля идентификации.
        field_type (QVariant.Type): Тип поля.

    Returns:
        str: Условие вида ``"field" in (1, 2, 3)``.
    """
    if field_type == QVariant.String:
        ids_str = ", ".join("'{}'".format(str(v).replace("'", "''"))
                            for v in selected_values)
    else:
        ids_str = ", ".join(str(v) for v in selected_values)
    return f'"{id_field}" in ({ids_str})'


def split_at_marker(subset_string):
    """Делит фильтр на базовое условие и блок пользователя.

    Args:
        subset_string (str): Текущий фильтр слоя.

    Returns:
        tuple[str, str]: ``(base_condition, user_block)``.
    """
    if not subset_string:
        return "", ""
    idx = subset_string.find(MARKER)
    if idx == -1:
        return subset_string.strip(), ""
    base = subset_string[:idx].strip()
    if base.upper().endswith(" AND"):
        base = base[:-4].strip()
    elif base.upper() == "AND":
        base = ""
    user_block = subset_string[idx:].strip()
    return base, user_block


def parse_user_block(user_block):
    """Извлекает имя поля и значения из блока ``-- user selection``.

    Args:
        user_block (str): Блок фильтра с маркером.

    Returns:
        tuple[str | None, list | None]: ``(field_name, values)``.
    """
    if not user_block:
        return None, None
    body = user_block
    if body.startswith(MARKER):
        body = body[len(MARKER):].strip()
    if body.lower().startswith("and"):
        body = body[3:].strip()
    m = re.search(r'["\']?([^"\'\s]+)["\']?\s+in\s*\(([^)]*)\)',
                  body, re.IGNORECASE | re.DOTALL)
    if not m:
        return None, None
    field_name = m.group(1)
    values_raw = m.group(2)
    values = []
    for token in re.findall(r"'((?:[^']|'')*)'|([^,\s]+)", values_raw):
        str_val, num_val = token
        if str_val != "":
            values.append(str_val.replace("''", "'"))
        elif num_val:
            values.append(num_val)
    return field_name, values


def select_features_by_values(layer, field_name, values):
    """Выделяет объекты по значениям поля через серверный запрос.

    Args:
        layer (QgsVectorLayer): Слой для поиска.
        field_name (str): Имя поля.
        values (list): Значения для поиска.

    Returns:
        list[int] | None: ID найденных объектов; ``None``, если поле
        не найдено.
    """
    idx = layer.fields().indexFromName(field_name)
    if idx == -1:
        return None
    fld = layer.fields()[idx]
    if fld.type() == QVariant.String:
        vals_str = ", ".join("'{}'".format(str(v).replace("'", "''")) for v in values)
    else:
        vals_str = ", ".join(str(v) for v in values
                             if str(v).replace('.', '', 1).replace('-', '', 1).isdigit())
        if not vals_str:
            return []
    request = QgsFeatureRequest()
    request.setFilterExpression(f'"{field_name}" in ({vals_str})')
    request.setSubsetOfAttributes([idx])
    request.setFlags(QgsFeatureRequest.NoGeometry)
    request.setLimit(len(values) * 2 + 1)
    return [feat.id() for feat in layer.getFeatures(request)]


def apply_filter_to_layer(layer):
    """Применяет фильтр ``-- user selection`` к одному слою.

    Не проверяет режим редактирования — это делает вызывающий код
    через :func:`_ensure_not_editing` до вызова. Если слой всё же
    редактируется, возвращает статус ``"editable"``.

    Args:
        layer (QgsVectorLayer): Слой.

    Returns:
        tuple[str, str]: ``(status, message)``.
    """
    selected_ids = layer.selectedFeatureIds()
    if not selected_ids:
        return "no_selection", f"{layer.name()}: нет выделенных объектов"
    if layer.isEditable():
        return "editable", layer.name()
    id_field = detect_id_field(layer)
    if not id_field:
        return "no_field", layer.name()
    fld = layer.fields().field(id_field)
    field_type = fld.type() if fld is not None else QVariant.Int
    idx = layer.fields().indexFromName(id_field)
    selected_values = [feat[idx] for feat in layer.getFeatures(selected_ids)]
    if not selected_values:
        return "empty", f"{layer.name()}: пустые значения поля {id_field}"
    condition = build_condition(selected_values, id_field, field_type)
    base_condition, _ = split_at_marker(layer.subsetString() or "")
    new_filter = (f"{base_condition}\n{MARKER}\nand\n{condition}"
                  if base_condition else f"{MARKER}\n{condition}")
    layer.setSubsetString(new_filter)
    layer.removeSelection()
    return "ok", f"{layer.name()} → {id_field}"


def clear_filter_on_layer(layer):
    """Снимает фильтр ``-- user selection`` и выделяет объекты из него.

    Не проверяет режим редактирования — это делает вызывающий код
    через :func:`_ensure_not_editing` до вызова. Если слой всё же
    редактируется, возвращает статус ``"editable"``.

    Args:
        layer (QgsVectorLayer): Слой.

    Returns:
        tuple[str, str | None]: ``(status, message)``. Статус — ``"ok"``,
        ``"no_marker"``, ``"editable"``, ``"parse_error"``, ``"not_found"``.
    """
    current = layer.subsetString() or ""
    if MARKER not in current:
        return "no_marker", None
    if layer.isEditable():
        return "editable", layer.name()
    _, user_block = split_at_marker(current)
    field_name, values = parse_user_block(user_block)
    base_condition, _ = split_at_marker(current)
    layer.setSubsetString(base_condition if base_condition else None)
    if not field_name or not values:
        return "parse_error", f"{layer.name()}: не удалось разобрать блок"
    sel_ids = select_features_by_values(layer, field_name, values)
    if sel_ids is None:
        return "parse_error", f"{layer.name()}: поле '{field_name}' не найдено"
    if not sel_ids:
        return "not_found", f"{layer.name()}: объекты не найдены"
    layer.removeSelection()
    layer.selectByIds(sel_ids)
    layer.triggerRepaint()
    return "ok", layer.name()


def _ensure_not_editing(editable_layers):
    """Проверяет, что слои не редактируются, не сохраняя изменения.

    Если среди ``editable_layers`` есть слой с несохранёнными правками
    (``isModified()``), показывает предупреждение с просьбой сохранить
    объекты и закрыть редактирование вручную, и возвращает ``False``.
    Если правок нет — закрывает редактирование через
    ``commitChanges()`` (сохранять нечего).

    Args:
        editable_layers (list[QgsVectorLayer]): Слои в режиме
            редактирования.

    Returns:
        bool: ``True``, если все слои закрыты и операцию можно
        продолжать; ``False`` — если есть несохранённые изменения
        или закрыть не удалось.
    """
    modified = [l for l in editable_layers if l.isModified()]
    if modified:
        names = "\n".join(f"• {l.name()}" for l in modified)
        QMessageBox.warning(
            None, "Несохранённые изменения",
            "В следующих слоях есть несохранённые объекты:\n\n"
            f"{names}\n\n"
            "Сохраните изменения и закройте редактирование вручную, "
            "затем повторите операцию."
        )
        return False

    failed = []
    for l in editable_layers:
        if not l.commitChanges():
            failed.append(l.name())
    if failed:
        QMessageBox.warning(
            None, "Не удалось закрыть редактирование",
            "Не удалось закрыть редактирование для слоёв:\n\n"
            + "\n".join(f"• {n}" for n in failed)
        )
        return False
    return True


# ============================================================
# Класс плагина
# ============================================================
class FilteredSelectionPlugin:
    """Плагин «Filtered selection»: панель с четырьмя кнопками фильтрации.

    Подсказки кнопок 1 и 3 динамически дополняются именем активного
    слоя и обновляются при смене активного слоя.

    Attributes:
        iface (QgisInterface): Интерфейс QGIS.
        toolbar (QToolBar | None): Панель инструментов плагина.
        actions (list[QAction]): Действия на панели.
    """

    TOOLBAR_NAME = "FilteredSelectionToolbar"
    TOOLBAR_TITLE = "Filtered selection"

    def __init__(self, iface):
        """Инициализирует плагин.

        Args:
            iface (QgisInterface): Интерфейс QGIS.
        """
        self.iface = iface
        self.toolbar = None
        self.actions = []

    # ----- lifecycle -----
    def initGui(self):
        """Создаёт панель инструментов и добавляет её в главное окно.

        Иконки загружаются из папки плагина. Подсказки кнопок 1 и 3
        динамически дополняются именем активного слоя.
        """
        self._remove_toolbar()

        self.toolbar = QToolBar(self.TOOLBAR_TITLE, self.iface.mainWindow())
        self.toolbar.setObjectName(self.TOOLBAR_NAME)
        self.toolbar.setMovable(True)
        self.iface.addToolBar(self.toolbar)

        specs = [
            ("layer",     "Отобразить выделенные объекты",               self.btn_apply_active),
            ("layers",    "Отобразить выделенные объекты во всех слоях", self.btn_apply_all),
            ("clear",     "Снять фильтр слоя",                           self.btn_clear_active),
            ("clear_all", "Снять фильтр во всех слоях",                  self.btn_clear_all),
        ]

        for kind, tooltip, handler in specs:
            action = QAction(load_icon(kind), "", self.iface.mainWindow())
            action.setToolTip(tooltip)
            action.triggered.connect(lambda checked=False, h=handler: h())
            self.toolbar.addAction(action)
            self.actions.append(action)

        for action in self.toolbar.actions():
            widget = self.toolbar.widgetForAction(action)
            if widget:
                widget.setFixedSize(32, 32)
                widget.setToolTip(action.toolTip())

        self._update_tooltips()

        try:
            self.iface.currentLayerChanged.connect(self._update_tooltips)
        except Exception:
            pass

        self.toolbar.show()

    def unload(self):
        """Удаляет панель и действия при выгрузке плагина."""
        try:
            self.iface.currentLayerChanged.disconnect(self._update_tooltips)
        except Exception:
            pass
        self._remove_toolbar()

    def _remove_toolbar(self):
        """Удаляет существующую панель с именем ``TOOLBAR_NAME``."""
        if self.toolbar is not None:
            self.iface.mainWindow().removeToolBar(self.toolbar)
            self.toolbar.setParent(None)
            self.toolbar.deleteLater()
            self.toolbar = None
            self.actions = []
            return
        for tb in self.iface.mainWindow().findChildren(QToolBar, self.TOOLBAR_NAME):
            self.iface.mainWindow().removeToolBar(tb)
            tb.setParent(None)
            tb.deleteLater()

    def _update_tooltips(self, *args):
        """Обновляет подсказки кнопок 1 и 3 с именем активного слоя.

        Args:
            *args: Аргументы сигнала ``currentLayerChanged``.
        """
        if not self.actions or len(self.actions) < 4:
            return
        layer = self._get_active_vector_layer()
        layer_name = f" {layer.name()}" if layer else ""

        tips = {
            0: "Отобразить выделенные объекты слоя" + layer_name,
            1: "Отобразить выделенные объекты во всех слоях",
            2: "Снять фильтр слоя" + layer_name,
            3: "Снять фильтр во всех слоях",
        }

        for i, action in enumerate(self.actions):
            tip = tips.get(i, action.toolTip())
            action.setToolTip(tip)
            widget = self.toolbar.widgetForAction(action) if self.toolbar else None
            if widget:
                widget.setToolTip(tip)

    # ----- handlers -----
    def _get_active_vector_layer(self):
        """Возвращает активный векторный слой или ``None``."""
        layer = self.iface.activeLayer()
        return layer if isinstance(layer, QgsVectorLayer) else None

    def _report(self, statuses, ok_prefix):
        """Показывает сводное сообщение по результатам обработки слоёв."""
        ok = [m for s, m in statuses if s == "ok"]
        editable = [m for s, m in statuses if s == "editable"]
        problems = [(s, m) for s, m in statuses
                    if s in ("no_field", "empty", "parse_error", "not_found")]
        msg = f"{ok_prefix}: {len(ok)}"
        if ok:
            msg += "\n" + "\n".join(f"✓ {m}" for m in ok if m)
        if editable:
            msg += "\n\nОткрыты для редактирования (закройте):\n" + \
                   "\n".join(f"• {n}" for n in editable)
        if problems:
            msg += "\n\nПредупреждения:\n" + "\n".join(f"• {m}" for s, m in problems if m)
        self.iface.messageBar().pushInfo("Filtered selection", msg)

    def btn_apply_active(self):
        """Кнопка 1: фильтр по выделенным объектам активного слоя.

        Если активный слой открыт для редактирования и содержит
        несохранённые правки, выводится предупреждение с просьбой
        сохранить объекты и закрыть редактирование вручную.
        """
        layer = self._get_active_vector_layer()
        if not layer:
            self.iface.messageBar().pushInfo("Filtered selection",
                                             "Активный слой не векторный.")
            return
        if not layer.selectedFeatureIds():
            self.iface.messageBar().pushInfo(
                "Filtered selection",
                f"{layer.name()}: нет выделенных объектов."
            )
            return
        if layer.isEditable():
            if not _ensure_not_editing([layer]):
                return
        status, message = apply_filter_to_layer(layer)
        if status == "ok":
            self.iface.messageBar().pushSuccess("Filtered selection",
                                                f"Применено: {message}")
        elif status == "editable":
            QMessageBox.warning(None, "Редактирование активно",
                                f"Слой '{message}' открыт для редактирования.")
        elif status == "no_selection":
            self.iface.messageBar().pushInfo("Filtered selection", message)
        else:
            self.iface.messageBar().pushWarning("Filtered selection", message)

    def btn_clear_active(self):
        """Кнопка 3: снять фильтр с активного слоя и выделить объекты.

        Если активный слой открыт для редактирования и содержит
        несохранённые правки, выводится предупреждение с просьбой
        сохранить объекты и закрыть редактирование вручную.
        """
        layer = self._get_active_vector_layer()
        if not layer:
            self.iface.messageBar().pushInfo("Filtered selection",
                                             "Активный слой не векторный.")
            return
        current = layer.subsetString() or ""
        if MARKER not in current:
            self.iface.messageBar().pushInfo("Filtered selection",
                                             "В слое нет фильтра user selection.")
            return
        if layer.isEditable():
            if not _ensure_not_editing([layer]):
                return
        status, message = clear_filter_on_layer(layer)
        if status == "ok":
            self.iface.messageBar().pushSuccess("Filtered selection",
                                                f"Снято: {message}")
        elif status == "no_marker":
            self.iface.messageBar().pushInfo("Filtered selection",
                                             "В слое нет фильтра user selection.")
        elif status == "editable":
            QMessageBox.warning(None, "Редактирование активно",
                                f"Слой '{message}' открыт для редактирования.")
        else:
            self.iface.messageBar().pushWarning("Filtered selection", message)

    def btn_apply_all(self):
        """Кнопка 2: фильтр во всех слоях с выделенными объектами.

        Если среди слоёв с выделением есть редактируемые с
        несохранёнными правками, выводится предупреждение с просьбой
        сохранить объекты и закрыть редактирование вручную.
        """
        layers = [l for l in QgsProject.instance().mapLayers().values()
                  if isinstance(l, QgsVectorLayer) and l.selectedFeatureIds()]
        if not layers:
            self.iface.messageBar().pushInfo("Filtered selection",
                                             "Нет слоёв с выделенными объектами.")
            return
        editable = [l for l in layers if l.isEditable()]
        if editable:
            if not _ensure_not_editing(editable):
                return
        statuses = [apply_filter_to_layer(l) for l in layers]
        self._report(statuses, "Применено к слоям")

    def btn_clear_all(self):
        """Кнопка 4: снять фильтр во всех слоях, где он есть.

        Если среди слоёв с фильтром user selection есть редактируемые
        с несохранёнными правками, выводится предупреждение с просьбой
        сохранить объекты и закрыть редактирование вручную.
        """
        layers = [l for l in QgsProject.instance().mapLayers().values()
                  if isinstance(l, QgsVectorLayer) and MARKER in (l.subsetString() or "")]
        if not layers:
            self.iface.messageBar().pushInfo("Filtered selection",
                                             "Нет слоёв с фильтром user selection.")
            return
        editable = [l for l in layers if l.isEditable()]
        if editable:
            if not _ensure_not_editing(editable):
                return
        statuses = [clear_filter_on_layer(l) for l in layers]
        self._report(statuses, "Снято с слоёв")


# ============================================================
# Запуск из Python редактора кода QGIS
# ============================================================

#print("__name__ =", repr(__name__))
#print("__file__ определён:", "__file__" in globals())

if __name__ in ("__main__", "__console__"):
    # Запуск из Python редактора кода QGIS
    from qgis.utils import iface
    _plugin = FilteredSelectionPlugin(iface)
    _plugin.initGui()
    globals()["_filtered_selection_plugin"] = _plugin
    print("Filtered selection: панель создана вручную.")

# ============================================================
# Чтобы убрать панель после запуска
# ============================================================
# if "_filtered_selection_plugin" in globals():
#    _filtered_selection_plugin.unload()
#    del _filtered_selection_plugin