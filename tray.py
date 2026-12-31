"""Publish the single Z13 Studio tray item through the session D-Bus."""

import logging
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib


ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
WATCHER = "org.kde.StatusNotifierWatcher"
MICROPHONE_ITEM = 4
ITEM = Gio.DBusNodeInfo.new_for_xml("""
<node><interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="u" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
</interface></node>
""").interfaces[0]
MENU = Gio.DBusNodeInfo.new_for_xml("""
<node><interface name="com.canonical.dbusmenu">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <signal name="ItemsPropertiesUpdated">
    <arg type="a(ia{sv})"/><arg type="a(ias)"/>
  </signal>
  <method name="GetLayout">
    <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
    <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
  </method>
  <method name="GetGroupProperties">
    <arg type="ai" direction="in"/><arg type="as" direction="in"/>
    <arg type="a(ia{sv})" direction="out"/>
  </method>
  <method name="GetProperty">
    <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
  </method>
  <method name="Event">
    <arg type="i" direction="in"/><arg type="s" direction="in"/>
    <arg type="v" direction="in"/><arg type="u" direction="in"/>
  </method>
  <method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
  <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
  <method name="AboutToShowGroup">
    <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
  </method>
</interface></node>
""").interfaces[0]


def icon_pixmap(icon_name):
    source = Path(__file__).parent / "assets" / f"{icon_name}.svg"
    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(source), 48, 48, True)
    except GLib.Error:
        return []
    if not pixbuf.get_has_alpha():
        pixbuf = pixbuf.add_alpha(False, 0, 0, 0)
    width, height = pixbuf.get_width(), pixbuf.get_height()
    pixels, stride = pixbuf.get_pixels(), pixbuf.get_rowstride()
    argb = bytearray()
    for row in range(height):
        rgba = pixels[row * stride:row * stride + width * 4]
        for red, green, blue, alpha in zip(rgba[0::4], rgba[1::4], rgba[2::4], rgba[3::4]):
            argb.extend((alpha, red, green, blue))
    return [(width, height, bytes(argb))]


class StudioTray:
    def __init__(self, connection, *, toggle_panel, open_main, quit_app,
                 toggle_mic=None, icon_name="io.github.z13studio.Z13Studio"):
        self.connection = connection
        self.objects = ()
        self.watch = None
        if connection is None:
            return
        self.actions = {1: toggle_panel, 2: open_main}
        labels = {1: "Быстрая панель", 2: "Открыть Z13 Studio"}
        if toggle_mic is not None:
            self.actions[MICROPHONE_ITEM] = toggle_mic
            labels[MICROPHONE_ITEM] = "Шумоподавление микрофона"
        self.actions[3] = quit_app
        labels[3] = "Выйти"
        self.menu = {0: {"children-display": GLib.Variant("s", "submenu")}}
        for item, label in labels.items():
            self.menu[item] = {"label": GLib.Variant("s", label), "enabled": GLib.Variant("b", True),
                               "visible": GLib.Variant("b", True)}
        if toggle_mic is not None:
            self.menu[MICROPHONE_ITEM].update({
                "toggle-type": GLib.Variant("s", "checkmark"),
                "toggle-state": GLib.Variant("i", 0),
            })
        pixmap = icon_pixmap(icon_name)
        self.item_properties = {
            "Category": GLib.Variant("s", "Hardware"),
            "Id": GLib.Variant("s", "z13-studio"),
            "Title": GLib.Variant("s", "Z13 Studio"),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("u", 0),
            "IconName": GLib.Variant("s", icon_name),
            "IconPixmap": GLib.Variant("a(iiay)", pixmap),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (icon_name, pixmap, "Z13 Studio", "")),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }
        self.menu_properties = {
            "Version": GLib.Variant("u", 4),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }
        self.objects = (
            connection.register_object(ITEM_PATH, ITEM, self._item_call, self._get_property, None),
            connection.register_object(MENU_PATH, MENU, self._menu_call, self._get_property, None),
        )
        self.watch = Gio.bus_watch_name_on_connection(connection, WATCHER, Gio.BusNameWatcherFlags.NONE,
                                                     self._watcher_appeared, None)

    def close(self):
        if self.watch is not None:
            Gio.bus_unwatch_name(self.watch)
            self.watch = None
        for object_id in self.objects:
            self.connection.unregister_object(object_id)
        self.objects = ()

    def update_microphone(self, enabled):
        if not self.objects or MICROPHONE_ITEM not in self.menu:
            return
        properties = self.menu[MICROPHONE_ITEM]
        if properties["toggle-state"].get_int32() == int(enabled):
            return
        value = GLib.Variant("i", int(enabled))
        properties["toggle-state"] = value
        signal = GLib.Variant("(a(ia{sv})a(ias))", ([(MICROPHONE_ITEM, {"toggle-state": value})], []))
        self.connection.emit_signal(None, MENU_PATH, "com.canonical.dbusmenu", "ItemsPropertiesUpdated", signal)

    def _watcher_appeared(self, connection, _name, owner):
        connection.call(owner, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                        GLib.Variant("(s)", (ITEM_PATH,)), None, Gio.DBusCallFlags.NONE, 3000,
                        None, self._registered)

    @staticmethod
    def _registered(connection, result):
        try:
            connection.call_finish(result)
        except GLib.Error as error:
            logging.getLogger(__name__).debug("Tray registration failed: %s", error)

    def _get_property(self, _conn, _sender, path, _interface, name):
        properties = self.item_properties if path == ITEM_PATH else self.menu_properties
        return properties[name]

    def _item_call(self, _conn, _sender, _path, _interface, method, _params, invocation):
        invocation.return_value(None)
        self.actions[1 if method == "Activate" else 2]()

    def _properties(self, item, names):
        return {name: value for name, value in self.menu[item].items() if not names or name in names}

    def _layout(self, item, depth, names):
        children = []
        if item == 0 and depth != 0:
            children = [GLib.Variant("(ia{sv}av)", (child, self._properties(child, names), []))
                        for child in self.actions]
        return item, self._properties(item, names), children

    def _menu_call(self, _conn, _sender, _path, _interface, method, params, invocation):
        args = params.unpack()
        try:
            if method == "GetLayout":
                result = GLib.Variant("(u(ia{sv}av))", (1, self._layout(*args)))
            elif method == "GetGroupProperties":
                items, names = args
                result = GLib.Variant("(a(ia{sv}))", ([(item, self._properties(item, names))
                                                       for item in (items or self.menu) if item in self.menu],))
            elif method == "GetProperty":
                item, name = args
                result = GLib.Variant("(v)", (self.menu[item][name],))
            elif method == "AboutToShow":
                result = GLib.Variant("(b)", (False,))
            elif method == "AboutToShowGroup":
                result = GLib.Variant("(aiai)", ([], [item for item in args[0] if item not in self.menu]))
            elif method in ("Event", "EventGroup"):
                events = (args,) if method == "Event" else args[0]
                unknown = [item for item, *_ in events if item not in self.menu]
                if method == "Event" and unknown:
                    raise KeyError(unknown[0])
                result = GLib.Variant("(ai)", (unknown,)) if method == "EventGroup" else None
                invocation.return_value(result)
                for item, event, _, _ in events:
                    if event == "clicked" and item in self.actions:
                        self.actions[item]()
                return
        except KeyError:
            invocation.return_dbus_error("com.canonical.dbusmenu.Error.InvalidMenuItem", "No such menu item or property")
            return
        invocation.return_value(result)
