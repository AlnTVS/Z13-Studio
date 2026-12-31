# RNNoise 0.2 на XDNA2

Встроенная модель RNNoise 0.2 обрабатывает монофонический поток 48 кГц
по 480 сэмплов. На XDNA2 переносятся скалярные произведения int8
для второй свёртки и шести матриц трёх GRU. Хост выполняет FFT, расчёт
признаков, активации, хранит состояние GRU и восстанавливает звук.
Паузы обрабатываются штатным алгоритмом RNNoise, который пропускает
нейронную сеть на кадрах тишины.

Точка входа `npu_backend.NpuNoiseSuppressor` принимает NumPy-массив
`float32` формы `(480,)` с амплитудой от −1 до +1. Метод `process`
возвращает такой же массив и вероятность присутствия речи. Один
экземпляр хранит состояние одного непрерывного потока. Контекстный
менеджер освобождает аппаратные и хостовые ресурсы при выходе.

## Выполнение

Рабочий набор состоит из `libz13-rnnoise-npu.so`, `aie.xclbin` и
`insts_main_sequence.bin`. Требуются доступ к `/dev/accel/accel0`,
подходящий драйвер `amdxdna` и одинаковая версия XRT и его плагина XDNA.
Сборку проверяли в Arch Linux на Strix Halo с XRT 2.21.75 и плагином
2.21.75. Переменные `XILINX_XRT` и `LD_LIBRARY_PATH` нужно задать перед
запуском Python, если используется отдельный пользовательский XRT.

## Пересборка

Скопируйте этот каталог в рабочий каталог. Установите или распакуйте в
отдельный каталог загружаемые инструменты AMD. К версионированным исходникам
в этом каталоге относятся `backend.cc`, `gemv.cc`, `gemv.py`, скрипты
сборки. Сторонняя модель, бинарники и инструменты AMD не включаются.

Для сборки хостовой библиотеки нужны C/C++ компиляторы и заголовки XRT.
В проверенной среде использовались системные заголовки и библиотеки
XRT 2.21.75 из каталога, заданного в `XILINX_XRT`.

```sh
curl -fLO https://deb.debian.org/debian/pool/main/r/rnnoise/rnnoise_0.2+ds.orig.tar.xz &&
{ printf "%s  %s\n" db2718ee4a0b294bfbbe198fe94aabfdc8cd0d77cb9cd95d76c7a818ad805f0b rnnoise_0.2+ds.orig.tar.xz | sha256sum -c -; } &&
tar -xJf rnnoise_0.2+ds.orig.tar.xz &&
bash build-host.sh "$PWD/rnnoise-0.2" "$PWD"
```

Для пересборки `.xclbin` нужны Python 3.14 с numpy 2.5.5, cloudpickle,
ml_dtypes, `xclbinutil` в PATH, а также два распакованных в один каталог
официальных wheel. Скрипт использует компиляторы из подкаталогов
`llvm-aie` и `mlir_aie` этого каталога.

- [AMD MLIR-AIE 1.5.0](https://github.com/Xilinx/mlir-aie/releases/tag/v1.5.0).
  Проверенный Linux wheel для CPython 3.14 имеет SHA-256
  `4dba6ac7db8b3e630e1b6820e43c88bdc4388fd4de772aeae262cd63edaf2d28`.
- [AMD Peano 22.0.0.2026120415+f09f544d](https://github.com/Xilinx/llvm-aie/releases/tag/nightly).
  Проверенный x86-64 wheel имеет SHA-256
  `596f45e759bb6892d67a8009a88958eaa21db0f978142facd065c6473fb92424`.

```sh
bash build-kernel.sh "/path/to/extracted/toolchain"
```

Скрипт записывает `aie.xclbin` и `insts_main_sequence.bin` рядом с
исходниками. Исходники и модель загружаются отдельно из
[Debian RNNoise 0.2+ds](https://deb.debian.org/debian/pool/main/r/rnnoise/).
SHA-256 оригинального `rnnoise_0.2+ds.orig.tar.xz` равен
`db2718ee4a0b294bfbbe198fe94aabfdc8cd0d77cb9cd95d76c7a818ad805f0b`.
Сборка исключает отладочные float-копии квантованных весов, как штатная
сборка RNNoise. Лицензии RNNoise, AIE API и MLIR-AIE приложены.

Из корня Studio установите собранный комплект командой `/usr/bin/python3 install.py --with-npu npu_files`. Эта сборка не является обязательной для CPU. Полную сборку NPU из этого публичного комплекта в финальном прогоне не выполняли.
