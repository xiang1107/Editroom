#include "timeline.h"

#include <QApplication>
#include <QElapsedTimer>
#include <QMouseEvent>
#include <QWheelEvent>
#include <QtTest/QTest>

static void check(bool ok, const char *message) {
    if (!ok) qFatal("%s", message);
}

static bool until(const std::function<bool()> &ready) {
    QElapsedTimer clock;
    clock.start();
    while (!ready() && clock.elapsed() < 3500) QTest::qWait(10);
    return ready();
}

static void holdAt(TimelineView &view, QPoint point, Qt::KeyboardModifiers modifiers = {}) {
    QMouseEvent move(QEvent::MouseMove, QPointF(point), QPointF(view.mapToGlobal(point)),
                     Qt::NoButton, Qt::LeftButton, modifiers);
    QApplication::sendEvent(&view, &move);
}

int main(int argc, char **argv) {
    QApplication app(argc, argv);
    TimelineView view;
    view.resize(671, 155);
    view.setSnapping(false);
    TimelineTrack track{};
    track.video = true;
    track.enabled = true;
    track.id = "video";
    track.number = 1;
    const auto clip = [](int start, int end, const char *id) {
        TimelineClip item{};
        item.start = start;
        item.end = end;
        item.id = id;
        item.name = id;
        item.speed = 1;
        return item;
    };
    track.clips = {clip(150, 200, "first"), clip(430, 470, "next")};
    int first = -1, span = 0, sought = -1, moved = -1, trim = -1, marker = -1;
    view.viewChanged = [&](int start, int count, int) { first = start; span = count; };
    view.seek = [&](int frame) { sought = frame; };
    view.moveSelection = [&](int frame, const QString &row, const QString &anchor) {
        check(row == "video" && anchor == "first", "Dragged the wrong clip or track");
        moved = frame;
    };
    view.trimSelection = [&](bool head, int offset) {
        check(!head, "Grabbed the wrong clip edge");
        trim = offset;
    };
    view.moveMarker = [&](const QString &id, int frame) {
        check(id == "marker", "Moved the wrong marker");
        marker = frame;
    };
    view.setProject(900, 30, {track}, {{"marker", 180, "Marker", "red"}});
    view.show();
    view.zoom(3.0);
    view.setFirstVisibleFrame(100);
    check(first == 100 && span == 300, "Did not set a zoomed viewport");
    const auto x = [&](int frame) { return 53 + 2 * (frame - first); };
    const QPoint right(649, 60);

    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(x(115), 48));
    holdAt(view, right);
    check(until([&] { return first >= 155 && view.selectedClips().size() == 2; }),
          "A right-edge marquee did not reach the previously invisible clip");
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, right);
    int resting = first;
    QTest::qWait(90);
    check(first == resting && sought < 0, "Marquee release scrolled or sought unexpectedly");

    view.clearSelection();
    view.setFirstVisibleFrame(100);
    const QPoint grabbed(x(170), 60);
    QTest::mousePress(&view, Qt::LeftButton, Qt::ShiftModifier, grabbed);
    holdAt(view, right, Qt::ShiftModifier);
    check(until([&] { return first >= 160; }), "Clip move did not autoscroll");
    const int target = first + 298 - (170 - 150);
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::ShiftModifier, right);
    check(moved == target, "Clip drop ignored the amount of scrolling");

    view.setFirstVisibleFrame(100);
    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(x(200) - 2, 60));
    holdAt(view, right);
    check(until([&] { return first >= 160; }), "Clip edge drag did not autoscroll");
    const int edgeShift = first + 298 - 199;
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, right);
    check(trim == edgeShift, "Trim offset lost the original content position");

    view.setFirstVisibleFrame(100);
    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(x(180), 33));
    holdAt(view, QPoint(649, 33));
    check(until([&] { return first >= 160; }), "Marker drag did not autoscroll");
    const int markerTarget = first + 298;
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, QPoint(649, 33));
    check(marker == markerTarget, "Marker did not follow the mouse across the viewport change");

    int rangeOut = -1;
    view.moveRangeEdge = [&](bool inPoint, int frame) {
        check(!inPoint, "Moved the wrong range handle");
        rangeOut = frame;
    };
    view.setRange(105, 220);
    view.setFirstVisibleFrame(100);
    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(x(220), 21));
    holdAt(view, QPoint(649, 21));
    check(until([&] { return first >= 160; }), "The range handle did not autoscroll");
    const int lastMark = first + 298;
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, QPoint(649, 21));
    check(rangeOut == lastMark, "Range handle ignored content moving underneath");
    view.setRange(-1, -1);

    view.setFirstVisibleFrame(420);
    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(x(455), 12));
    holdAt(view, QPoint(54, 12));
    check(until([&] { return first <= 390 && sought <= 391; }), "Ruler scrubbing did not scroll left");
    view.clearSelection();
    resting = first;
    QTest::qWait(90);
    check(first == resting, "Clearing a selection did not stop autoscroll");
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, QPoint(54, 12));

    view.setFirstVisibleFrame(596);
    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(x(700), 12));
    holdAt(view, QPoint(660, 12));
    check(until([&] { return first == 600 && sought == 899; }), "Right-edge scrub did not stop at the timeline limit");
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, QPoint(660, 12));
    view.zoomToFit();
    QTest::mousePress(&view, Qt::LeftButton, Qt::NoModifier, QPoint(200, 12));
    holdAt(view, QPoint(660, 12));
    QTest::qWait(90);
    check(first == 0 && span == 900, "Fit-to-window timeline started scrolling");
    QTest::mouseRelease(&view, Qt::LeftButton, Qt::NoModifier, QPoint(660, 12));
    const auto wheel = [&](QPoint pixels, QPoint angle, Qt::KeyboardModifiers modifiers = {}) {
        const QPoint position(400, 60);
        QWheelEvent event(QPointF(position), QPointF(view.mapToGlobal(position)), pixels, angle,
                          Qt::NoButton, modifiers, Qt::ScrollUpdate, false);
        QApplication::sendEvent(&view, &event);
        return event.isAccepted();
    };
    view.setPosition(450);
    check(wheel({}, QPoint(0, 120), Qt::ControlModifier) && first == 150 && span == 600,
          "Ctrl+wheel did not zoom around the playhead");
    check(wheel({}, QPoint(0, -120), Qt::ShiftModifier) && first == 214,
          "Shift+wheel did not scroll horizontally");
    check(!wheel(QPoint(-1, 18), {}) && first == 214,
          "A mostly vertical swipe scrolled sideways");
    check(wheel(QPoint(15, 3), {}) && first == 199, "A sideways gesture did not scroll");
    view.zoom(2.0);
    view.setFirstVisibleFrame(100);
    wheel(QPoint(-1, 0), {});
    wheel(QPoint(-1, 0), {});
    check(first == 101, "Sub-frame touchpad motion was lost or counted twice");
    view.setFirstVisibleFrame(0);
    wheel(QPoint(110, 0), {});
    check(first == 0, "Horizontal movement crossed the start of the timeline");
    qInfo("PASS: Ctrl wheel zoom, Shift wheel pan, dominant-axis scrolling and fractional motion");
    qInfo("PASS: timeline autoscroll preserves drag coordinates and stops at release, cancellation, or a boundary");
}
