"""Плагин QGIS «Filtered selection»."""


def classFactory(iface):
    """Фабрика плагина, вызываемая QGIS при загрузке.

    Args:
        iface (QgisInterface): Интерфейс QGIS, через который плагин
            получает доступ к главному окну, панелям и message bar.

    Returns:
        FilteredSelectionPlugin: Экземпляр плагина.
    """
    from .filtered_selection import FilteredSelectionPlugin
    return FilteredSelectionPlugin(iface)