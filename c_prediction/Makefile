CC ?= cc
CFLAGS ?= -O3 -std=c11 -Wall -Wextra -pedantic -fPIC
UNAME_S := $(shell uname -s)

ifeq ($(UNAME_S),Darwin)
    SO_EXT := dylib
    LDFLAGS ?= -dynamiclib
    PYTHON_BIN ?= python3
    PYTHON_ARCH := $(shell $(PYTHON_BIN) -c 'import platform;print(platform.machine())' 2>/dev/null)
    ifeq ($(PYTHON_ARCH),arm64)
        ARCH_FLAGS ?= -arch arm64
    else ifeq ($(PYTHON_ARCH),x86_64)
        ARCH_FLAGS ?= -arch x86_64
    else
        ARCH_FLAGS ?=
    endif
else
    SO_EXT := so
    LDFLAGS ?= -shared
    ARCH_FLAGS ?=
endif

TARGET := libprediction_module.$(SO_EXT)
SRCS := prediction_module.c
INCLUDES := prediction_module.h

.PHONY: all clean

all: $(TARGET)

$(TARGET): $(SRCS) $(INCLUDES)
	$(CC) $(ARCH_FLAGS) $(CFLAGS) $(LDFLAGS) -o $@ $(SRCS) -lm

clean:
	rm -f $(TARGET)

