// Spreads a wallpaper named <name>-span<N>.<ext>, which holds N pictures side
// by side, across N screens: counting screens from the left, screen k shows
// picture k mod N. A lone screen shows the first picture.
//
// Omarchy's own background plugin stays in charge of every wallpaper and keeps
// drawing underneath. This plugin only covers it, one layer up, while the
// current wallpaper is a span wallpaper, and lets every click through to it.
// It is an add-on rather than a clone of omarchy.background because owed (the
// owe wallpaper engine) enables omarchy.background each time it starts, and
// enabling a built-in switches its clones off.
//
// Nothing tells a plugin that the wallpaper changed (theme scripts call the
// built-in's IPC), so this watches the link they all repoint.
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import QtQuick
import qs.Commons
import qs.Ui

Item {
  id: root

  readonly property string currentDir: Quickshell.env("HOME") + "/.local/state/omarchy/current"
  // The current wallpaper when it is a span wallpaper, otherwise "".
  property string path: ""

  function spanCount(file) {
    var match = /-span(\d+)\.[^./]+$/.exec(String(file || ""))
    var count = match ? parseInt(match[1], 10) : 1
    return count >= 1 ? count : 1
  }

  function refresh() {
    if (readlink.running) readlink.again = true
    else readlink.running = true
  }

  function take(file) {
    file = String(file || "").trim()
    // A theme switch repoints the link before it moves the new theme into
    // place, so the target can be missing for a moment. The move is watched
    // too and reads the link again.
    if (!file) return
    path = spanCount(file) >= 2 && !Util.isVideoPath(file) ? file : ""
  }

  Component.onCompleted: refresh()

  Process {
    id: readlink
    property bool again: false
    command: ["readlink", "-e", root.currentDir + "/background"]
    stdout: StdioCollector {
      onStreamFinished: root.take(text)
    }
    onExited: {
      if (!again) return
      again = false
      running = true
    }
  }

  Process {
    id: watcher
    running: true
    command: ["inotifywait", "-m", "-q", "-e", "create,moved_to", "--format", "%f", root.currentDir]
    stdout: SplitParser {
      onRead: function(name) {
        if (name === "background" || name === "theme") root.refresh()
      }
    }
    onExited: rewatch.start()
  }

  Timer {
    id: rewatch
    interval: 5000
    onTriggered: {
      watcher.running = true
      root.refresh()
    }
  }

  Variants {
    model: Quickshell.screens

    PanelWindow {
      id: panel
      required property var modelData

      screen: modelData
      // Mapped while a span wallpaper is current, so the window has a size to
      // decode for, and until it has faded out after one.
      visible: !remapGuard.remapping && (root.path !== "" || content.opacity > 0)
      anchors { top: true; bottom: true; left: true; right: true }
      color: "transparent"
      mask: Region {}

      // Shares the built-in's namespace so its Hyprland layer rule (no
      // open animation) applies here too. The bottom layer sits above the
      // built-in's background layer and below every window.
      WlrLayershell.namespace: "omarchy-background"
      WlrLayershell.layer: WlrLayer.Bottom
      WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
      exclusionMode: ExclusionMode.Ignore

      ScreenMoveRemap {
        id: remapGuard
        window: panel
      }

      // How many screens sit left of this one (or above it at the same x).
      readonly property int slot: {
        var before = 0
        var screens = Quickshell.screens
        for (var i = 0; i < screens.length; i++) {
          var other = screens[i]
          if (other.name === modelData.name) continue
          if (other.x < modelData.x || (other.x === modelData.x && other.y < modelData.y)) before += 1
        }
        return before
      }

      // `back` holds the picture on screen; a new one loads into `front`,
      // fades in over it, and then becomes the back picture.
      property string backPath: ""
      property string frontPath: ""
      property bool loaded: false
      readonly property bool shown: root.path !== "" && loaded

      function take() {
        var next = root.path
        if (!next) return
        if (!backPath || content.opacity === 0) {
          frontPath = ""
          backPath = next
        } else if (next === backPath) {
          fadeIn.stop()
          frontPath = ""
        } else {
          frontPath = next
        }
      }

      Connections {
        target: root
        function onPathChanged() { panel.take() }
      }
      Component.onCompleted: take()

      // Where a picture lands: the whole span image, scaled so one picture
      // covers the screen and placed so this screen's picture is centred.
      function frameFor(image, file) {
        var count = root.spanCount(file)
        if (image.implicitWidth <= 0 || image.implicitHeight <= 0) return Qt.rect(0, 0, width, height)
        var aspect = image.implicitWidth / count / image.implicitHeight
        var pictureWidth = Math.max(width, height * aspect)
        var pictureHeight = pictureWidth / aspect
        return Qt.rect(-(slot % count) * pictureWidth - (pictureWidth - width) / 2,
          -(pictureHeight - height) / 2, pictureWidth * count, pictureHeight)
      }

      // Decode only as wide as the screens it spans.
      function decodeWidth(file) {
        return Math.ceil(width * screen.devicePixelRatio) * root.spanCount(file)
      }

      Item {
        id: content
        anchors.fill: parent
        opacity: panel.shown ? 1 : 0
        Behavior on opacity {
          NumberAnimation { duration: Style.duration(250); easing.type: Easing.OutCubic }
        }
        onOpacityChanged: {
          if (opacity > 0 || panel.shown) return
          panel.frontPath = ""
          panel.backPath = ""
          panel.loaded = false
        }

        Image {
          id: back
          readonly property rect frame: panel.frameFor(back, panel.backPath)
          x: frame.x; y: frame.y; width: frame.width; height: frame.height
          source: panel.backPath && panel.width > 0 ? Util.fileUrl(panel.backPath) : ""
          sourceSize.width: panel.decodeWidth(panel.backPath)
          asynchronous: true
          smooth: true
          onStatusChanged: {
            if (status !== Image.Ready) return
            panel.loaded = true
            if (panel.frontPath === panel.backPath) {
              panel.frontPath = ""
              front.opacity = 0
            }
          }
        }

        Image {
          id: front
          readonly property rect frame: panel.frameFor(front, panel.frontPath)
          x: frame.x; y: frame.y; width: frame.width; height: frame.height
          opacity: 0
          source: panel.frontPath && panel.width > 0 ? Util.fileUrl(panel.frontPath) : ""
          sourceSize.width: panel.decodeWidth(panel.frontPath)
          asynchronous: true
          smooth: true
          onStatusChanged: {
            if (status === Image.Ready && panel.frontPath) fadeIn.restart()
          }
        }

        NumberAnimation {
          id: fadeIn
          target: front
          property: "opacity"
          from: 0
          to: 1
          duration: Style.duration(300)
          easing.type: Easing.OutCubic
          // The back image takes over the same file, served from the pixmap
          // cache, and drops the front one once it is ready.
          onFinished: panel.backPath = panel.frontPath
        }
      }
    }
  }
}
