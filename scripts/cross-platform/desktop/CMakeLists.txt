cmake_minimum_required(VERSION 3.16)
project(EditroomDesktop VERSION 0.1.0 LANGUAGES CXX)

include(GNUInstallDirs)

find_package(QT NAMES Qt6 Qt5 REQUIRED COMPONENTS Widgets Multimedia MultimediaWidgets Network)
find_package(Qt${QT_VERSION_MAJOR} REQUIRED COMPONENTS Widgets Multimedia MultimediaWidgets Network)

add_executable(editroom-desktop WIN32 main.cpp timeline.cpp audio_scrubber.cpp)
target_compile_features(editroom-desktop PRIVATE cxx_std_17)
target_link_libraries(editroom-desktop PRIVATE
    Qt${QT_VERSION_MAJOR}::Widgets Qt${QT_VERSION_MAJOR}::Multimedia Qt${QT_VERSION_MAJOR}::MultimediaWidgets
    Qt${QT_VERSION_MAJOR}::Network
)
set_target_properties(editroom-desktop PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/bin/$<0:>"
)
configure_file(../room_probe.py bin/room_probe.py COPYONLY)
configure_file(../editroom_mcp.py bin/editroom_mcp.py COPYONLY)

option(EDITROOM_BUILD_TESTS "Build the desktop interaction and audio tests" OFF)
if(EDITROOM_BUILD_TESTS)
    enable_testing()
    find_package(Qt${QT_VERSION_MAJOR} REQUIRED COMPONENTS Test)
    add_executable(editroom-timeline-test tests/timeline_navigation.cpp timeline.cpp)
    target_compile_features(editroom-timeline-test PRIVATE cxx_std_17)
    target_include_directories(editroom-timeline-test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
    target_link_libraries(editroom-timeline-test PRIVATE Qt${QT_VERSION_MAJOR}::Test Qt${QT_VERSION_MAJOR}::Widgets)
    add_test(NAME editroom-timeline-navigation COMMAND editroom-timeline-test)
    set_tests_properties(editroom-timeline-navigation PROPERTIES ENVIRONMENT "QT_QPA_PLATFORM=offscreen" TIMEOUT 25)
    add_executable(editroom-scrub-audio-test tests/audio_scrubber_pcm.cpp audio_scrubber.cpp)
    target_compile_features(editroom-scrub-audio-test PRIVATE cxx_std_17)
    target_include_directories(editroom-scrub-audio-test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
    target_link_libraries(editroom-scrub-audio-test PRIVATE Qt${QT_VERSION_MAJOR}::Multimedia)
    add_test(NAME editroom-scrub-audio COMMAND editroom-scrub-audio-test)
endif()

set(EDITROOM_BACKEND_DIR "${CMAKE_INSTALL_LIBEXECDIR}/editroom")
file(RELATIVE_PATH EDITROOM_BACKEND_RELATIVE
    "${CMAKE_INSTALL_FULL_BINDIR}" "${CMAKE_INSTALL_FULL_LIBEXECDIR}/editroom/room_probe.py")
target_compile_definitions(editroom-desktop PRIVATE
    EDITROOM_INSTALLED_BACKEND="${EDITROOM_BACKEND_RELATIVE}"
)
set(CMAKE_INSTALL_DEFAULT_DIRECTORY_PERMISSIONS
    OWNER_READ OWNER_WRITE OWNER_EXECUTE GROUP_READ GROUP_EXECUTE WORLD_READ WORLD_EXECUTE
)
install(TARGETS editroom-desktop RUNTIME DESTINATION "${CMAKE_INSTALL_BINDIR}")
install(FILES ../room_probe.py ../editroom_mcp.py DESTINATION "${EDITROOM_BACKEND_DIR}")

if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    set(EDITROOM_UBUNTU_MLT_DIR "" CACHE PATH "Built Ubuntu HDR MLT runtime to include in the package")
    set(EDITROOM_MEDIA_DEPENDS melt ffmpeg)
    if(EDITROOM_UBUNTU_MLT_DIR)
        if(NOT QT_VERSION_MAJOR EQUAL 6)
            message(FATAL_ERROR "The Ubuntu HDR MLT package requires a Qt 6 desktop build.")
        endif()
        foreach(file IN ITEMS bin/melt-7 lib/libmlt-7.so.7 lib/mlt-7/libmltqt6.so
                lib/mlt-7/libmltrubberband.so share/mlt-7/profiles share/doc/editroom-mlt/mlt-source.tar.gz)
            if(NOT EXISTS "${EDITROOM_UBUNTU_MLT_DIR}/${file}")
                message(FATAL_ERROR "HDR MLT runtime is missing ${file}. Build it with build_ubuntu_hdr_mlt.sh.")
            endif()
        endforeach()
        set(EDITROOM_MLT_DESTINATION "${EDITROOM_BACKEND_DIR}/mlt")
        file(RELATIVE_PATH EDITROOM_MELT_RELATIVE "${CMAKE_INSTALL_FULL_BINDIR}"
            "${CMAKE_INSTALL_FULL_LIBEXECDIR}/editroom/editroom-melt"
        )
        target_compile_definitions(editroom-desktop PRIVATE EDITROOM_INSTALLED_MELT="${EDITROOM_MELT_RELATIVE}")
        install(PROGRAMS linux/editroom-melt DESTINATION "${EDITROOM_BACKEND_DIR}")
        install(PROGRAMS "${EDITROOM_UBUNTU_MLT_DIR}/bin/melt-7" DESTINATION "${EDITROOM_MLT_DESTINATION}/bin"
            RENAME melt
        )
        file(GLOB EDITROOM_MLT_LIBRARIES "${EDITROOM_UBUNTU_MLT_DIR}/lib/libmlt-*.so.*"
            "${EDITROOM_UBUNTU_MLT_DIR}/lib/libmlt++-*.so.*")
        install(FILES ${EDITROOM_MLT_LIBRARIES} DESTINATION "${EDITROOM_MLT_DESTINATION}/lib")
        install(DIRECTORY "${EDITROOM_UBUNTU_MLT_DIR}/lib/mlt-7" DESTINATION "${EDITROOM_MLT_DESTINATION}/lib"
            FILES_MATCHING PATTERN "*.so"
        )
        install(DIRECTORY "${EDITROOM_UBUNTU_MLT_DIR}/share/mlt-7" DESTINATION "${EDITROOM_MLT_DESTINATION}/share")
        install(DIRECTORY "${EDITROOM_UBUNTU_MLT_DIR}/share/doc/editroom-mlt/"
            DESTINATION "${CMAKE_INSTALL_DATADIR}/doc/editroom-desktop/mlt")
        install(FILES ../build_ubuntu_hdr_mlt.sh DESTINATION "${CMAKE_INSTALL_DATADIR}/doc/editroom-desktop/mlt")
        set(EDITROOM_MEDIA_DEPENDS ffmpeg libqt6svg6 libqt6svgwidgets6 libqt6xml6t64 libgdk-pixbuf-2.0-0
            libpango-1.0-0 libpangoft2-1.0-0 libfontconfig1 libexif12 libxml2 libsamplerate0
            librubberband2 libfftw3-double3 libebur128-1)
    endif()

    install(FILES linux/com.wonderassembly.Editroom.desktop DESTINATION "${CMAKE_INSTALL_DATADIR}/applications")
    install(FILES linux/com.wonderassembly.Editroom.xml DESTINATION "${CMAKE_INSTALL_DATADIR}/mime/packages")
    install(FILES ../../../Editroom/Assets.xcassets/AppIcon.appiconset/icon_256x256@1x.png
        DESTINATION "${CMAKE_INSTALL_DATADIR}/icons/hicolor/256x256/apps"
        RENAME com.wonderassembly.Editroom.png
    )
    install(FILES ../../../LICENSE DESTINATION "${CMAKE_INSTALL_DATADIR}/doc/editroom-desktop" RENAME copyright)

    if(QT_VERSION_MAJOR EQUAL 6)
        # The DEB build targets Ubuntu 24.04's Qt, FFmpeg and MLT packages.
        set(CPACK_GENERATOR DEB)
        set(CPACK_PACKAGE_NAME editroom-desktop)
        set(CPACK_PACKAGE_CONTACT "Editroom contributors")
        set(CPACK_PACKAGE_DESCRIPTION_SUMMARY "Editroom timeline editor for Linux")
        set(CPACK_DEBIAN_PACKAGE_SECTION video)
        set(CPACK_DEBIAN_FILE_NAME DEB-DEFAULT)
        string(JOIN ", " CPACK_DEBIAN_PACKAGE_DEPENDS
            python3 ${EDITROOM_MEDIA_DEPENDS}
            libqt6core6t64 libqt6gui6t64 libqt6widgets6t64 libqt6network6t64 libqt6multimedia6 libqt6multimediawidgets6
            qt6-qpa-plugins gstreamer1.0-libav gstreamer1.0-plugins-good
        )
        set(CPACK_DEBIAN_PACKAGE_RECOMMENDS "qt6-wayland")
        include(CPack)
    endif()
endif()
