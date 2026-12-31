.PHONY: check test install-local run
check:
	/usr/bin/python3 install.py --check
test:
	/usr/bin/python3 -m unittest discover -s tests -v
install-local:
	/usr/bin/python3 install.py
run: mic_pipewire.so
	/usr/bin/python3 z13_studio.py

mic_pipewire.so: mic_pipewire.cpp
	$(CXX) -std=gnu++17 -O2 -Wall -fPIC -shared $< -o $@ $$(pkg-config --cflags --libs libpipewire-0.3 webrtc-audio-processing-1) -Wl,-z,defs
