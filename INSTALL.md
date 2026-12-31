# Установка

Проверенная конфигурация — Arch Linux x86-64, GNOME Wayland, GZ302EA, z13ctl 1.4.4. Другие конфигурации не проверены. Устанавливайте Studio от обычного пользователя.

## Подготовка

Проверьте модель и работу z13ctl.

```sh
cat /sys/class/dmi/id/product_name
z13ctl list
z13ctl status
systemctl --user status z13ctl.socket z13ctl.service
```

Установите z13ctl отдельно по [инструкции проекта](https://dahui.github.io/z13ctl/installation/). Для Arch доступен пакет AUR `z13ctl-bin`. Проверьте права на устройства по инструкции z13ctl. После изменения групп может потребоваться повторный вход. Studio не требует z13gui.

Нужны системный Python, GTK 4.10 или новее, PyGObject, Cairo, NumPy, PipeWire, WirePlumber, pipewire-pulse, libpulse, RNNoise и WebRTC Audio Processing 1. Установщик собирает мост на месте. Нужны C++ компилятор и pkg-config. В Arch соответствующие пакеты включают `gtk4 python-gobject python-cairo python-numpy pipewire wireplumber pipewire-pulse libpulse rnnoise webrtc-audio-processing-1 gcc pkgconf`. Версию и наличие WebRTC проверьте через `pkg-config --modversion webrtc-audio-processing-1` при сборке.

## Запуск

Скачайте `z13-studio-linux.tar.gz` и `SHA256SUMS` из приложений к выпуску в Releases. Только архив выпуска сверяется по этому файлу. Автоматический архив GitHub «Source code» упакован отдельно. При работе с чистой копией репозитория начните с `install.py --check`.

```sh
sha256sum -c SHA256SUMS &&
tar -xzf z13-studio-linux.tar.gz &&
cd z13-studio &&
/usr/bin/python3 install.py --check &&
/usr/bin/python3 install.py &&
~/.local/bin/z13-studio
```

Для запуска в фоне при входе и назначения кнопки Armoury Crate на быструю панель используйте вместо обычной установки

```sh
/usr/bin/python3 install.py --autostart --bind-armoury-button
```

Назначение кнопки может временно заблокировать пользовательскую службу z13gui. Возврат описан в [UNINSTALL.md](UNINSTALL.md). Для другого префикса используйте `--prefix ПУТЬ`. Его каталог share должен входить в XDG_DATA_DIRS для появления ярлыка. Чтобы увидеть список путей без записи файлов или обращения к systemd, добавьте `--dry-run`.

## Первое включение

Откройте `~/.local/bin/z13-studio --microphone`, выберите физический вход и включите фильтр. В приложении звонков выберите Z13 AI Microphone. «Послушать себя» использует короткую запись в оперативной памяти. Автозапуск микрофона включается отдельно. При отключении виртуального входа по умолчанию Studio восстанавливает предыдущий доступный вход.

Для панели используйте `z13-studio --quick-panel`. В GNOME значку требуется поддержка StatusNotifierItem, а позиционирование панели может использовать XWayland. Проверьте службу кнопки командой `systemctl --user status z13-studio-armoury-button.service`. При конфликте проверьте настройки InputPlumber.

## Дополнительные вычислители

По умолчанию используется RNNoise на CPU. DeepFilterNet и NPU требуют отдельных совместимых компонентов и явного подключения при установке. Подробнее см. [THIRD_PARTY.md](THIRD_PARTY.md). Для NPU нужны AMD XDNA 2, драйвер amdxdna, доступ к /dev/accel/accel0 и совместимые XRT и плагин XDNA. Проверенная связка использовала XRT и плагин 2.21.75. Не меняйте системный XRT ради Studio. При недоступности ускорителя приложение возвращается к CPU. Экономия батареи не подтверждена.

## Диагностика

- Если устройство недоступно, проверьте z13ctl и права пользователя.
- После обновления библиотек повторите `/usr/bin/python3 install.py --check` и установку для пересборки моста.
- Если гарнитура отключена, явно выбранный вход выдаёт тишину до её возвращения. Выберите другой физический вход или автоматический режим.
- При переходе с NPU на CPU проверьте доступ к устройству, совместимость XRT и наличие файлов ускорителя. Фактический режим отображается на странице микрофона.
- Для восстановления питания выберите штатный профиль устройства. Не переносите лимиты и кривые вентиляторов с другой машины без проверки.
