cmake_minimum_required(VERSION 3.16)
project(hscant_sdk C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)

add_library(hscant STATIC src/hscant.c)
target_include_directories(hscant PUBLIC include)
target_link_libraries(hscant PUBLIC winusb cfgmgr32)

if(MSVC)
    target_compile_options(hscant PRIVATE /W3)
else()
    target_compile_options(hscant PRIVATE -Wall -Wextra)
endif()

add_executable(list_devices examples/list_devices.c)
target_link_libraries(list_devices PRIVATE hscant)

add_executable(send_receive examples/send_receive.c)
target_link_libraries(send_receive PRIVATE hscant)
