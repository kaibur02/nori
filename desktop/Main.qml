import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window

ApplicationWindow {
    id: overlay
    width: 570; height: 205
    visible: false
    color: "transparent"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    property string phase: "idle"
    property string line: "I’m here when you need me."
    property string provider: "codex"
    property string proposal: ""
    property string shownProposal: ""
    property string notice: ""
    property bool listening: false
    property bool transcribing: false
    property string deskCue: ""
    property string shownDeskCue: ""
    property string details: ""
    property string corner: "right"
    property bool panelOpen: false
    property var history: []
    property var modelProblems: []
    property var providers: ["codex", "claude", "opencode"]
    function pose() {
        if (listening || phase === "listen") return 0;
        if (phase === "confirm") return 1;
        if (phase === "handoff") return 3;
        if (phase === "report") return 4;
        if (phase === "paused" || phase === "models") return 5;
        return 2;
    }
    function setEvent(e) {
        if (e.voice_check) {
            if (visible && phase === "confirm" && shownProposal === e.proposal && proposal === e.proposal)
                bridge.send("voice-ready", e.voice_check);
            return;
        }
        if (e.phase === "hide-overlay") {
            shownProposal = "";
            visible = false;
            return;
        }
        if (["locked", "hidden", "idle"].includes(e.phase)) {
            phase = e.phase;
            proposal = "";
            shownProposal = "";
            listening = false;
            transcribing = false;
            notice = "";
            deskCue = "";
            visible = false;
            if (e.phase === "locked") { panel.visible = false; panelOpen = false; }
            return;
        }
        const openingPanel = e.phase === "panel";
        if (!openingPanel) phase = e.phase || phase;
        line = e.text || line;
        provider = e.provider || provider;
        proposal = e.proposal || "";
        if (shownProposal !== proposal) shownProposal = "";
        listening = e.listening || false;
        transcribing = e.transcribing || false;
        deskCue = e.desk_cue || "";
        notice = e.notice || "";
        details = e.details || "";
        modelProblems = e.model_problems || [];
        corner = e.corner || corner;
        if (e.text && phase === "report") history = [e.text].concat(history).slice(0, 30);
        if (openingPanel) { panelOpen = true; panel.visible = true; panel.requestActivate(); return; }
        visible = true;
        if (e.receipt) bridge.send("seen", e.receipt);
        if (corner === "left") x = 24; else x = Screen.width - width - 24;
    }
    onFrameSwapped: {
        if (visible && listening && deskCue && shownDeskCue !== deskCue) {
            shownDeskCue = deskCue;
            bridge.send("desk-cue", deskCue);
        }
        if (visible && phase === "confirm" && proposal && shownProposal !== proposal) {
            shownProposal = proposal;
            bridge.send("proposal-shown", proposal);
        }
    }
    Connections { target: bridge; function onEventReceived(e) { overlay.setEvent(e) } }

    // Controls above this area get the click first.
    MouseArea {
        anchors.fill: parent
        onClicked: bridge.send("hide-overlay")
    }

    RowLayout {
        anchors.fill: parent
        spacing: -2
        Image {
            Layout.preferredWidth: 185; Layout.preferredHeight: 185
            Layout.alignment: Qt.AlignBottom
            source: "qrc:/artwork/nori-poses.png"
            sourceClipRect: Qt.rect((overlay.pose() % 3) * 512, Math.floor(overlay.pose() / 3) * 512, 512, 512)
            fillMode: Image.PreserveAspectFit
            smooth: true
        }
        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true
            Layout.topMargin: 8; Layout.bottomMargin: 8
            color: "#faf8f2"; radius: 18; border.color: "#9bae9e"; border.width: 1
            ColumnLayout {
                anchors.fill: parent; anchors.margins: 12; spacing: 5
                RowLayout {
                    Layout.fillWidth: true
                    Label { text: "NORI"; font.bold: true; font.letterSpacing: 2; color: "#163b37" }
                    Item { Layout.fillWidth: true }
                    Label { text: overlay.provider.toUpperCase(); color: "#4e6560"; font.pixelSize: 10 }
                    ToolButton { text: "×"; onClicked: bridge.dismiss() }
                }
                Label {
                    Layout.fillWidth: true; Layout.fillHeight: true
                    text: overlay.line; wrapMode: Text.WordWrap; font.pixelSize: 15; color: "#163b37"
                    verticalAlignment: Text.AlignVCenter; maximumLineCount: 3; elide: Text.ElideRight
                }
                Label {
                    visible: overlay.phase === "confirm" && text.length > 0
                    Layout.fillWidth: true; elide: Text.ElideRight
                    text: overlay.listening ? qsTr("Listening…") : overlay.transcribing ? qsTr("Transcribing…") : overlay.notice
                    color: "#4e6560"; font.pixelSize: 12
                }
                RowLayout {
                    Layout.fillWidth: true; spacing: 5
                    Button { visible: overlay.phase === "confirm"; text: "Approve"; highlighted: true; onClicked: bridge.send("approve", overlay.proposal) }
                    Button { visible: overlay.phase === "confirm"; text: "Cancel"; onClicked: bridge.send("cancel-proposal", overlay.proposal) }
                    Button { visible: ["work", "handoff", "paused"].includes(overlay.phase); text: "Pause"; onClicked: bridge.send("status", "pause") }
                    Button { visible: ["work", "handoff", "paused"].includes(overlay.phase); text: "Stop"; onClicked: bridge.send("status", "cancel") }
                    Button { visible: overlay.phase === "models"; text: "Choose replacement"; highlighted: true; onClicked: { panel.visible = true; panel.requestActivate() } }
                    Button { visible: overlay.phase === "models"; text: "Not now"; onClicked: bridge.send("hide-overlay") }
                    Item { Layout.fillWidth: true }
                    ToolButton { text: "Details"; onClicked: { panel.visible = true; panel.requestActivate() } }
                }
            }
        }
    }

    Window {
        id: panel; width: 430; height: 520; visible: false
        title: "Nori · Task details"
        color: "#faf8f2"
        Shortcut {
            sequence: "Escape"
            enabled: panel.active
            onActivated: { bridge.dismiss(); panel.visible = false; overlay.panelOpen = false }
        }
        Rectangle { anchors.fill: parent; color: "#faf8f2" }
        ColumnLayout {
            anchors.fill: parent; anchors.margins: 20; spacing: 12
            RowLayout {
                Label { text: "Nori’s desk"; font.pixelSize: 24; color: "#163b37"; font.family: "serif" }
                Item { Layout.fillWidth: true }
                ToolButton { text: "×"; onClicked: panel.visible = false }
            }
            Label { text: "CURRENT UPDATE"; font.pixelSize: 10; font.bold: true; color: "#4e6560" }
            Label { Layout.fillWidth: true; text: overlay.line; wrapMode: Text.WordWrap; font.pixelSize: 16; color: "#163b37" }
            Label { text: "DETAILS"; font.pixelSize: 10; font.bold: true; color: "#4e6560" }
            ScrollView { Layout.fillWidth: true; Layout.fillHeight: true
                TextArea { readOnly: true; wrapMode: TextEdit.Wrap; text: overlay.details || "No additional details yet."; color: "#163b37"; background: Rectangle { color: "#e6eee1"; radius: 8 } }
            }
            RowLayout {
                Label { text: "BACKEND"; color: "#4e6560"; font.pixelSize: 10 }
                ComboBox { model: overlay.providers; currentIndex: overlay.providers.indexOf(overlay.provider); onActivated: bridge.send("provider", currentText) }
                Item { Layout.fillWidth: true }
                Button { text: "History"; onClicked: bridge.send("history") }
                Button { text: "Usage"; onClicked: bridge.send("usage") }
            }
            // A model is gone or no longer free. Nothing is switched until you pick a replacement here.
            ColumnLayout {
                visible: overlay.modelProblems.length > 0
                Layout.fillWidth: true; spacing: 6
                Label { text: "A FREE MODEL IS GONE. NOTHING WAS SWITCHED."; font.pixelSize: 10; font.bold: true; color: "#8a3b2a" }
                Repeater {
                    model: overlay.modelProblems
                    delegate: ColumnLayout {
                        Layout.fillWidth: true; spacing: 3
                        required property var modelData
                        Label {
                            Layout.fillWidth: true; wrapMode: Text.WordWrap; color: "#163b37"; font.pixelSize: 13
                            text: modelData.where + ": " + modelData.model + " is " + modelData.status + "."
                        }
                        Label {
                            visible: modelData.alternatives.length === 0
                            Layout.fillWidth: true; wrapMode: Text.WordWrap; color: "#4e6560"; font.pixelSize: 12
                            text: "No verified free replacement is listed right now. Use Check again later, or set one with nori model-pair."
                        }
                        RowLayout {
                            visible: modelData.alternatives.length > 0
                            Layout.fillWidth: true
                            ComboBox {
                                id: choice
                                Layout.fillWidth: true
                                model: modelData.alternatives
                                textRole: "label"
                            }
                            Button {
                                text: "Replace"; highlighted: true
                                enabled: choice.currentIndex >= 0
                                onClicked: bridge.send("model-replace", modelData.slot + " " + modelData.alternatives[choice.currentIndex].id)
                            }
                        }
                    }
                }
                RowLayout {
                    Button { text: "Check again"; onClicked: bridge.send("models-check") }
                    Item { Layout.fillWidth: true }
                }
            }
            RowLayout {
                visible: overlay.proposal.length > 0
                Button { text: "Approve"; highlighted: true; onClicked: bridge.send("approve", overlay.proposal) }
                Button { text: "Cancel proposal"; onClicked: bridge.send("cancel-proposal", overlay.proposal) }
            }
            TextField {
                id: composer; Layout.fillWidth: true; placeholderText: "Ask Nori…"
                onAccepted: { if (text.length) bridge.send("text", text); text = "" }
            }
            RowLayout {
                Button { text: "Send"; onClicked: { if (composer.text.length) bridge.send("text", composer.text); composer.text = "" } }
                Item { Layout.fillWidth: true }
                Button { text: "Emergency stop"; onClicked: bridge.send("emergency") }
                Button { text: "Dismiss"; onClicked: { panel.visible = false; overlay.panelOpen = false } }
            }
        }
    }
}
