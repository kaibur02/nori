QT += core gui qml quick quickcontrols2 widgets
CONFIG += c++17
TEMPLATE = app
TARGET = nori-companion
SOURCES += main.cpp
RESOURCES += desktop.qrc
INCLUDEPATH += /usr/include
LIBS += -lLayerShellQtInterface
