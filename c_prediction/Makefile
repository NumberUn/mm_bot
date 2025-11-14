CC ?= cc
CFLAGS ?= -O3 -std=c11 -Wall -Wextra -pedantic -fPIC
UNAME_S := $(shell uname -s)

ifeq ($(UNAME_S),Darwin)
    SO_EXT := dylib
    LDFLAGS ?= -dynamiclib
else
    SO_EXT := so
    LDFLAGS ?= -shared
endif

TARGET := libprediction_module.$(SO_EXT)
SRCS := prediction_module.c
INCLUDES := prediction_module.h

.PHONY: all clean

all: $(TARGET)

$(TARGET): $(SRCS) $(INCLUDES)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(SRCS) -lm

clean:
	rm -f $(TARGET)

