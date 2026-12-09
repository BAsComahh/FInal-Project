import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: panel
    objectName: "liveUnitsPanel"
    required property var viewData
    required property string selectedUnit
    signal inspectRequested(string unitId)
    signal recoverRequested(string unitId)
    signal removeRequested(string unitId, int generation)
    signal restoreRequested(string unitId, int generation)
    readonly property Theme theme: Theme {}
    readonly property int generation: viewData.generation
    property string confirmingUnit: ""
    property int confirmingGeneration: -1
    property bool removedOpen: false

    function cancelConfirmation() {
        if (confirmingUnit === "")
            return false
        confirmingUnit = ""
        confirmingGeneration = -1
        return true
    }

    onVisibleChanged: if (!visible) cancelConfirmation()
    onViewDataChanged: {
        if (confirmingUnit !== "" && !viewData.rowsA.concat(viewData.rowsB).some(row => row.unitId === confirmingUnit))
            cancelConfirmation()
    }
    onGenerationChanged: {
        cancelConfirmation()
        removedOpen = false
    }

    radius: theme.radiusLg
    color: theme.bgSurface
    border.color: theme.border

    component Card: Rectangle {
        id: card
        required property var row
        readonly property bool removed: row.severity === "removed"
        readonly property bool danger: row.severity === "danger"
        readonly property bool warning: row.severity === "warning"
        readonly property bool selected: !removed && panel.selectedUnit === row.unitId
        readonly property bool confirming: panel.confirmingGeneration === panel.generation
                                           && panel.confirmingUnit === row.unitId
        readonly property color sideColor: row.side === "B" ? panel.theme.sideB : panel.theme.sideA
        width: parent.width
        height: contents.implicitHeight + 14
        radius: panel.theme.radiusMd
        color: danger ? panel.theme.dangerSoft : warning ? panel.theme.warningSoft
                      : selected ? panel.theme.accentSoft : panel.theme.bgSubtle
        border.color: danger ? panel.theme.dangerBorder : warning ? panel.theme.warningBorder
                             : selected ? panel.theme.accentBorder : panel.theme.border
        clip: true

        Rectangle {
            x: 1
            y: 5
            width: 3
            height: parent.height - 10
            radius: 1.5
            color: card.removed ? panel.theme.borderStrong : card.sideColor
        }

        ColumnLayout {
            id: contents
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.leftMargin: 11
            anchors.rightMargin: 8
            anchors.topMargin: 7
            spacing: 4

            AbstractButton {
                objectName: "inspect_" + card.row.unitId
                Layout.fillWidth: true
                enabled: !card.removed
                focusPolicy: Qt.TabFocus
                implicitHeight: label.implicitHeight
                Accessible.name: card.row.unitId + " " + card.row.name
                onClicked: panel.inspectRequested(card.row.unitId)
                contentItem: Column {
                    id: label
                    spacing: 2
                    Text {
                        width: parent.width
                        text: card.row.unitId + "  " + card.row.name
                        elide: Text.ElideRight
                        color: card.removed ? panel.theme.inkMuted : panel.theme.ink
                        font.pixelSize: panel.theme.textSm
                        font.weight: Font.DemiBold
                    }
                    Text {
                        visible: !card.removed
                        width: parent.width
                        text: card.row.statusText
                        wrapMode: Text.Wrap
                        color: card.danger ? panel.theme.modeRecovery : card.warning ? panel.theme.warning : panel.theme.inkSecondary
                        font.pixelSize: panel.theme.textXs
                    }
                }
                ToolTip.visible: hovered && card.row.details.length > 0
                ToolTip.text: card.row.details
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 5

                ConsoleButton {
                    objectName: "recover_" + card.row.unitId
                    visible: card.row.canRecover && !card.confirming
                    text: "Recover"
                    variant: "subtle"
                    implicitHeight: 24
                    leftPadding: 8
                    rightPadding: 8
                    focusPolicy: Qt.TabFocus
                    onClicked: panel.recoverRequested(card.row.unitId)
                }
                Item { Layout.fillWidth: true }
                ConsoleButton {
                    objectName: "cancelRemove_" + card.row.unitId
                    visible: !card.removed && card.confirming
                    text: "Cancel"
                    variant: "subtle"
                    implicitHeight: 24
                    leftPadding: 8
                    rightPadding: 8
                    focusPolicy: Qt.TabFocus
                    onClicked: panel.cancelConfirmation()
                }
                ConsoleButton {
                    objectName: (card.removed ? "restore_" : card.confirming ? "confirmRemove_" : "remove_") + card.row.unitId
                    text: card.removed ? "Restore" : card.confirming ? "Confirm" : "Remove"
                    variant: card.confirming ? "danger" : card.removed ? "subtle" : "ghost"
                    implicitHeight: 24
                    leftPadding: 8
                    rightPadding: 8
                    focusPolicy: Qt.TabFocus
                    onClicked: {
                        if (card.removed) {
                            panel.restoreRequested(card.row.unitId, panel.generation)
                        } else if (card.confirming) {
                            const generation = panel.confirmingGeneration
                            panel.cancelConfirmation()
                            panel.removeRequested(card.row.unitId, generation)
                        } else {
                            panel.confirmingGeneration = panel.generation
                            panel.confirmingUnit = card.row.unitId
                        }
                    }
                }
            }
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "Live Units"
                color: panel.theme.ink
                font.family: panel.theme.fontDisplay
                font.pixelSize: panel.theme.textLg
                font.weight: Font.DemiBold
                Layout.fillWidth: true
            }
            Text {
                text: String(panel.viewData.totalCount)
                color: panel.theme.inkSecondary
                font.family: panel.theme.fontMono
                font.pixelSize: panel.theme.textXs
            }
        }

        ScrollView {
            id: rosterScroll
            objectName: "liveUnitsScroll"
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            Column {
                width: rosterScroll.availableWidth - 7
                spacing: 6

                Repeater {
                    model: ["A", "B"]
                    Column {
                        id: group
                        required property string modelData
                        readonly property var rows: modelData === "A" ? panel.viewData.rowsA : panel.viewData.rowsB
                        width: parent.width
                        visible: rows.length > 0
                        spacing: 5
                        Text {
                            text: "List " + group.modelData
                            color: group.modelData === "A" ? panel.theme.sideA : panel.theme.sideB
                            font.pixelSize: panel.theme.textSm
                            font.weight: Font.DemiBold
                        }
                        Repeater {
                            model: group.rows
                            delegate: Card {
                                required property var modelData
                                row: modelData
                            }
                        }
                    }
                }

                ConsoleButton {
                    objectName: "removedUnitsToggle"
                    visible: panel.viewData.removedCount > 0
                    width: parent.width
                    text: (panel.removedOpen ? "▾  " : "▸  ") + "Removed (" + panel.viewData.removedCount + ")"
                    variant: "subtle"
                    implicitHeight: 28
                    focusPolicy: Qt.TabFocus
                    onClicked: panel.removedOpen = !panel.removedOpen
                }

                Repeater {
                    model: panel.removedOpen ? panel.viewData.removedRows : []
                    delegate: Card {
                        required property var modelData
                        row: modelData
                    }
                }
            }
        }
    }
}
