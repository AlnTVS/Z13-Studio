# Удаление

Завершайте работу микрофона вне звонка. Отключите его автозапуск и выбор виртуального входа по умолчанию в Studio. Проверьте физический вход в системном микшере.

Если назначали Armoury Crate, из каталога выпуска восстановите прежнюю привязку до удаления файлов

```sh
/usr/bin/python3 install.py --restore-armoury-button
systemctl --user status z13gui.service
```

Для любой установки завершите Studio и остановите службу микрофона. Если использовали `--prefix`, укажите тот же путь вместо `$HOME/.local`.

```sh
prefix="$HOME/.local"
"$prefix/bin/z13-studio" --quit
/usr/bin/python3 "$prefix/share/z13-studio/mic_service.py" --stop
```

Для диагностики остановки службы используйте `systemctl --user status z13-studio-microphone.service`, если она запускалась через systemd. Удалите ярлыки автозапуска из `${XDG_CONFIG_HOME:-$HOME/.config}/autostart/` и файлы обычной установки

- `~/.local/bin/z13-studio`
- `~/.local/share/z13-studio/`
- `~/.local/share/applications/io.github.z13studio.Z13Studio.desktop`
- `~/.local/share/icons/hicolor/scalable/apps/io.github.z13studio.Z13Studio.svg`

Для пользовательского префикса замените `~/.local` выбранным путём. Ярлык автозапуска микрофона называется `io.github.z13studio.Microphone.desktop`, ярлык Studio — `io.github.z13studio.Z13Studio.desktop`. Служба кнопки находится в `${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/z13-studio-armoury-button.service`. Службы и ярлыки автозапуска располагаются в `${XDG_CONFIG_HOME:-$HOME/.config}`, состояние восстановления кнопки — в `${XDG_STATE_HOME:-$HOME/.local/state}/z13-studio/`. Сохраните состояние до успешного восстановления кнопки. Настройки в каталоге конфигурации z13-studio можно оставить для повторной установки.

Удаление Studio не требует удаления z13ctl, XRT или общих системных пакетов. После повторного входа проверьте кнопку и системный вход звука.

Для ручного удаления стандартной установки после остановки служб используйте

```sh
prefix="$HOME/.local"
rm -f -- "$prefix/bin/z13-studio" "$prefix/share/applications/io.github.z13studio.Z13Studio.desktop" "$prefix/share/icons/hicolor/scalable/apps/io.github.z13studio.Z13Studio.svg"
rm -r -- "$prefix/share/z13-studio"
rm -f -- "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/io.github.z13studio.Z13Studio.desktop" "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/io.github.z13studio.Microphone.desktop"
```

Для другого префикса сначала присвойте переменной `prefix` точный путь
установки. Проверьте его перед удалением каталога. Службу кнопки предварительно
восстановите командой выше. Настройки и профили сохраняются.
