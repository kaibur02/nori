#include <QApplication>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickWindow>
#include <QSocketNotifier>
#include <QJsonDocument>
#include <QJsonObject>
#include <QMenu>
#include <QSystemTrayIcon>
#include <QIcon>
#include <QPixmap>
#include <QPainter>
#include <QTextStream>
#include <LayerShellQt/Window>
#include <unistd.h>

class Bridge : public QObject {
    Q_OBJECT
public:
    using QObject::QObject;
    Q_INVOKABLE void send(const QString &cmd, const QString &value = {}) {
        QJsonObject obj{{"cmd", cmd}, {"value", value}};
        QTextStream out(stdout); out << QJsonDocument(obj).toJson(QJsonDocument::Compact) << Qt::endl;
    }
    Q_INVOKABLE void dismiss() { send("dismiss"); }
signals:
    void eventReceived(const QVariantMap &event);
};

int main(int argc, char **argv) {
    QApplication app(argc, argv);
    app.setApplicationName("Nori PC Companion");
    app.setQuitOnLastWindowClosed(false);
    Bridge bridge;
    QQmlApplicationEngine engine;
    engine.rootContext()->setContextProperty("bridge", &bridge);
    engine.load(QUrl(QStringLiteral("qrc:/qml/Main.qml")));
    if (engine.rootObjects().isEmpty()) return 2;
    QObject *root = engine.rootObjects().first();
    LayerShellQt::Window *layer = nullptr;
    if (auto *window = qobject_cast<QQuickWindow *>(root)) {
        if ((layer = LayerShellQt::Window::get(window))) {
            layer->setWantsToBeOnActiveScreen(true);
            layer->setAnchors(LayerShellQt::Window::Anchors(LayerShellQt::Window::AnchorBottom) | LayerShellQt::Window::AnchorRight);
            layer->setMargins(QMargins(24, 0, 24, 24));
            layer->setLayer(LayerShellQt::Window::LayerOverlay);
            layer->setKeyboardInteractivity(LayerShellQt::Window::KeyboardInteractivityNone);
            layer->setActivateOnShow(false);
            layer->setScope("nori-companion");
        }
        QObject::connect(&bridge, &Bridge::eventReceived, window, [window]() {
            if (window->isVisible()) window->update();
        });
    }
    QObject::connect(&bridge, &Bridge::eventReceived, &app, [layer](const QVariantMap &event) {
        if (!layer) return;
        const bool left = event.value("corner").toString() == "left";
        const auto horizontal = left ? LayerShellQt::Window::AnchorLeft : LayerShellQt::Window::AnchorRight;
        layer->setAnchors(LayerShellQt::Window::Anchors(LayerShellQt::Window::AnchorBottom) | horizontal);
    });

    QPixmap trayPixmap(32, 32);
    trayPixmap.fill(Qt::transparent);
    {
        QPainter painter(&trayPixmap);
        painter.setRenderHint(QPainter::Antialiasing);
        painter.setBrush(QColor("#163b37"));
        painter.setPen(Qt::NoPen);
        painter.drawEllipse(2, 2, 28, 28);
        painter.setPen(QColor("#faf8f2"));
        QFont font = painter.font(); font.setBold(true); font.setPixelSize(20); painter.setFont(font);
        painter.drawText(trayPixmap.rect(), Qt::AlignCenter, "N");
    }
    QSystemTrayIcon tray(QIcon(trayPixmap), &app);
    tray.setToolTip("Nori PC Companion");
    QMenu trayMenu;
    auto *openAction = trayMenu.addAction("Open Nori panel");
    QObject::connect(openAction, &QAction::triggered, &bridge, [&bridge]() {
        bridge.send("panel");
    });
    trayMenu.addSeparator();
    QObject::connect(trayMenu.addAction("Dismiss overlay"), &QAction::triggered, &bridge, &Bridge::dismiss);
    QObject::connect(trayMenu.addAction("Hide Nori overlay"), &QAction::triggered, &bridge, &Bridge::dismiss);
    tray.setContextMenu(&trayMenu);
    QObject::connect(&tray, &QSystemTrayIcon::activated, &bridge, [&bridge](QSystemTrayIcon::ActivationReason reason) {
        if (reason == QSystemTrayIcon::Trigger || reason == QSystemTrayIcon::DoubleClick)
            bridge.send("panel");
    });
    tray.show();
    QSocketNotifier input(STDIN_FILENO, QSocketNotifier::Read);
    QObject::connect(&input, &QSocketNotifier::activated, &app, [&]() {
        static QByteArray pending;
        char buf[4096]; const auto n = ::read(STDIN_FILENO, buf, sizeof(buf));
        if (n <= 0) { input.setEnabled(false); return; }
        pending.append(buf, n);
        int newline;
        while ((newline = pending.indexOf('\n')) >= 0) {
            const auto line = pending.left(newline); pending.remove(0, newline + 1);
            QJsonParseError error;
            const auto doc = QJsonDocument::fromJson(line, &error);
            if (error.error == QJsonParseError::NoError && doc.isObject())
                emit bridge.eventReceived(doc.object().toVariantMap());
        }
    });
    return app.exec();
}
#include "main.moc"
