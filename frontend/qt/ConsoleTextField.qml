import QtQuick
import QtQuick.Controls

TextField {
    id: field
    required property Theme fieldTheme
    property color fieldBackground: fieldTheme.bgTrack
    property color unfocusedBorder: fieldTheme.border
    property bool highlightOnHover: false
    property bool emphasizeFocus: true
    readonly property bool focusEmphasized: activeFocus && emphasizeFocus

    color: fieldTheme.ink
    placeholderTextColor: fieldTheme.inkMuted
    selectionColor: fieldTheme.accentSoft
    selectedTextColor: fieldTheme.ink
    font.family: fieldTheme.fontBody
    font.pixelSize: fieldTheme.textSm
    leftPadding: 10
    rightPadding: 10
    background: Rectangle {
        radius: field.fieldTheme.radiusSm
        color: field.fieldBackground
        border.width: field.focusEmphasized ? 1.5 : 1
        border.color: field.focusEmphasized ? field.fieldTheme.selection
                      : (field.highlightOnHover && field.hovered ? field.fieldTheme.borderStrong : field.unfocusedBorder)
    }
}
