"""Model titles may be formatted; selection and raw-ID search must remain exact."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.settings.desktop_model_catalog_picker import ModelPickerDialog


@pytest.fixture(scope='module')
def qapp():
    return QApplication.instance() or QApplication([])


def test_catalog_formats_names_but_returns_exact_model_ids(qapp):
    models = ['vendor/glm5.2', 'minimax2.5', 'deepseek-v4.1-flash-1017',
              'deepseek-v4.1-flash-1024']
    dialog = ModelPickerDialog(None, candidates=models)
    assert [dialog._list.item(i).text() for i in range(4)] == [
        'GLM5.2', 'MiniMax2.5', 'DeepSeek-V4.1-Flash-1017', 'DeepSeek-V4.1-Flash-1024']
    assert dialog._list.item(0).toolTip() == models[0]
    dialog._list.item(2).setCheckState(Qt.CheckState.Unchecked)
    dialog._accept()
    assert dialog.chosen == [models[0], models[1], models[3]]
    dialog.deleteLater()


def test_catalog_search_accepts_both_display_names_and_raw_ids(qapp):
    dialog = ModelPickerDialog(None, candidates=['deepseek-flash-1017', 'vendor/glm5.2'],
                               provider='deepseek')
    for query in ['DeepSeek-V4.1', 'deepseek-flash-1017']:
        dialog._search.setText(query)
        assert [item.data(Qt.ItemDataRole.UserRole) for item in dialog._visible_items()] == [
            'deepseek-flash-1017']
    dialog._search.setText('vendor/glm')
    assert [item.text() for item in dialog._visible_items()] == ['GLM5.2']
    dialog.reject()
    dialog.deleteLater()
