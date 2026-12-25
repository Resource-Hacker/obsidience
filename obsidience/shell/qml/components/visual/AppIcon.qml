pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Window
import "../../api"

Item {
    id: root

    property string iconName: ""
    property var fallbackNames: []
    property real size: 22
    property color fallbackColor: "#67e8f9"
    property real fallbackOpacity: 0.72

    implicitWidth: size
    implicitHeight: size
    width: size
    height: size

    readonly property int _cacheTick: AppIconResolver.cacheRevision
    readonly property string resolvedSource: {
        void _cacheTick
        return AppIconResolver.resolveUrl(root.iconName, root.fallbackNames)
    }
    readonly property int pixelSize: Math.max(
        16,
        Math.round(root.size * Math.max(1, Screen.devicePixelRatio || 1))
    )
    readonly property bool imageReady: iconImage.source !== ""
        && iconImage.status === Image.Ready

    Image {
        id: iconImage

        anchors.fill: parent
        source: root.resolvedSource
        asynchronous: true
        smooth: true
        mipmap: true
        fillMode: Image.PreserveAspectFit
        sourceSize.width: root.pixelSize
        sourceSize.height: root.pixelSize
        opacity: root.imageReady ? 1.0 : 0.0
    }

    ShellIcon {
        anchors.centerIn: parent
        width: Math.max(14, Math.round(root.size * 0.82))
        height: width
        glyph: "application"
        iconColor: root.fallbackColor
        iconOpacity: root.fallbackOpacity
        visible: !root.imageReady
    }
}
