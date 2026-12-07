import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui

// Paper icon: opens the review-queue viewer (rq open). The badge counts unread
// entries in ~/.local/state/review-queue/queue.json, which `rq push` maintains.
BarWidget {
  id: root
  moduleName: "io.github.phoenix-rysing.review-queue"

  readonly property string home: Quickshell.env("HOME") || ""
  readonly property string manifest: (Quickshell.env("XDG_STATE_HOME") || home + "/.local/state") + "/review-queue/queue.json"
  readonly property string rqBin: home + "/.local/bin/rq"
  property int unread: 0
  property bool manifestLoaded: false

  FileView {
    id: manifestFile
    path: root.manifest
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      root.manifestLoaded = true
      root.parse(text())
    }
    onLoadFailed: {
      root.manifestLoaded = false
      root.unread = 0
    }
  }

  // FileView cannot watch a path that did not exist when the widget loaded.
  Timer {
    interval: 1000
    running: !root.manifestLoaded
    repeat: true
    onTriggered: manifestFile.reload()
  }

  function parse(content) {
    try {
      var parsed = JSON.parse(String(content || ""))
      var entries = (parsed && parsed.entries) || []
      var n = 0
      for (var i = 0; i < entries.length; i++) if (!entries[i].read) n++
      root.unread = n
    } catch (e) {
      root.unread = 0
    }
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰈙"
    slotSize: Style.bar.statusSlot
    tooltipText: root.unread > 0 ? (root.unread + " file" + (root.unread === 1 ? "" : "s") + " to review") : "Review queue (nothing unread)"

    onPressed: function(b) {
      if (!root.bar) return
      root.bar.run(root.rqBin + " open")
    }
  }

  Rectangle {
    visible: root.unread > 0
    width: 6
    height: 6
    radius: 3
    color: root.bar && root.bar.urgent && root.bar.urgent.a > 0 ? root.bar.urgent : "#e5484d"
    anchors.right: button.right
    anchors.top: button.top
    anchors.rightMargin: 3
    anchors.topMargin: 3
  }
}
