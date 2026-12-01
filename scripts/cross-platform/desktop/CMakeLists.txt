cmake_minimum_required(VERSION 3.16)
project(EditroomDesktop LANGUAGES CXX)

find_package(QT NAMES Qt6 Qt5 REQUIRED COMPONENTS Widgets Multimedia MultimediaWidgets)
find_package(Qt${QT_VERSION_MAJOR} REQUIRED COMPONENTS Widgets Multimedia MultimediaWidgets)

add_executable(editroom-desktop WIN32 main.cpp timeline.cpp)
target_compile_features(editroom-desktop PRIVATE cxx_std_17)
target_link_libraries(editroom-desktop PRIVATE
    Qt${QT_VERSION_MAJOR}::Widgets Qt${QT_VERSION_MAJOR}::Multimedia Qt${QT_VERSION_MAJOR}::MultimediaWidgets
)
set_target_properties(editroom-desktop PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/bin/$<0:>"
)
configure_file(../room_probe.py bin/room_probe.py COPYONLY)
