#include "timeline.h"

#include <QFileInfo>
#include <QMouseEvent>
#include <QPainter>

#include <algorithm>
#include <cmath>
#include <utility>

namespace {
constexpr int TrackLabelWidth = 53;
constexpr int RightMargin = 18;
constexpr int RulerHeight = 30;
constexpr int TrackHeight = 37;
}

TimelineView::TimelineView(QWidget *parent) : QWidget(parent) {
    setObjectName("timelineView");
    setAccessibleName(tr("Timeline"));
    setMinimumHeight(130);
}

void TimelineView::setProject(int frameCount, double frameRate, std::vector<TimelineTrack> tracks) {
    hasProject_ = true;
    frameCount_ = frameCount;
    fps_ = frameRate;
    position_ = 0;
    tracks_ = std::move(tracks);
    selected_.clear();
    setMinimumHeight(std::max(130, RulerHeight + int(tracks_.size()) * TrackHeight + 12));
    update();
}

void TimelineView::setPosition(int frame) {
    position_ = frame;
    update();
}

void TimelineView::setRange(int start, int end) {
    in_ = start;
    out_ = end;
    update();
}

void TimelineView::clearSelection() {
    selected_.clear();
    update();
    if (selectionChanged) selectionChanged();
}

double TimelineView::frameX(int frame) const {
    return TrackLabelWidth + double(frame) * std::max(1, width() - TrackLabelWidth - RightMargin)
        / frameCount_;
}

void TimelineView::paintEvent(QPaintEvent *) {
    QPainter painter(this);
    painter.fillRect(rect(), QColor("#171d28"));
    if (!frameCount_) {
        painter.setPen(QColor("#8591a5"));
        painter.drawText(rect(), Qt::AlignCenter,
                         hasProject_ ? tr("No clips on the timeline") : tr("No timeline open"));
        return;
    }

    painter.fillRect(QRect(0, 0, width(), RulerHeight), QColor("#202838"));
    const int laneWidth = std::max(1, width() - TrackLabelWidth - RightMargin);
    const int labelCount = std::max(1, laneWidth / 100);
    const int framesPerLabel = std::max(1, int(std::ceil(double(frameCount_) / labelCount)));
    const int wholeSecond = std::max(1, int(std::lround(fps_)));
    const int tick = framesPerLabel <= wholeSecond ? wholeSecond
        : ((framesPerLabel + wholeSecond - 1) / wholeSecond) * wholeSecond;
    for (int frame = 0; frame < frameCount_; frame += tick) {
        const int x = int(frameX(frame));
        painter.setPen(QColor("#a6b2c5"));
        painter.drawText(QRect(x + 5, 0, 90, RulerHeight - 4), Qt::AlignVCenter,
                         tr("%1 s").arg(frame / fps_, 0, 'f', 2));
        painter.setPen(QColor("#303b4e"));
        painter.drawLine(x, RulerHeight - 5, x, height());
    }

    const QFontMetrics metrics = painter.fontMetrics();
    int y = RulerHeight;
    for (const auto &track : tracks_) {
        painter.fillRect(QRect(0, y, TrackLabelWidth - 1, TrackHeight - 1), QColor("#202838"));
        painter.setPen(QColor("#c1cada"));
        const auto name = QString("%1%2").arg(track.video ? "V" : "A").arg(track.number);
        painter.drawText(QRect(0, y, TrackLabelWidth, TrackHeight), Qt::AlignCenter, name);
        for (const auto &clip : track.clips) {
            const double x = frameX(clip.start);
            const QRectF block(x, y + 4, std::max(1.0, frameX(clip.end) - x - 2), TrackHeight - 8);
            painter.setPen(clip.id == selected_ ? QPen(QColor("#c8d9ff"), 2) : Qt::NoPen);
            painter.setBrush(QColor(track.video ? "#354e86" : "#205647"));
            painter.drawRoundedRect(block, 4, 4);
            if (block.width() > 17) {
                painter.setPen(QColor("#e6edf8"));
                const auto label = metrics.elidedText(QFileInfo(clip.path).fileName(),
                                                       Qt::ElideRight, int(block.width()) - 14);
                painter.drawText(block.adjusted(7, 0, -7, 0), Qt::AlignVCenter, label);
            }
        }
        painter.setPen(QColor("#293446"));
        painter.drawLine(0, y + TrackHeight - 1, width(), y + TrackHeight - 1);
        y += TrackHeight;
    }

    if (in_ >= 0) {
        const double left = frameX(in_), right = frameX(out_);
        painter.fillRect(QRectF(left, 0, right - left, height()), QColor(153, 182, 255, 33));
        painter.setPen(QPen(QColor("#a7bcff"), 1));
        painter.drawLine(QPointF(left, 0), QPointF(left, height()));
        painter.drawLine(QPointF(right, 0), QPointF(right, height()));
    }
    const auto cursor = frameX(position_);
    painter.setPen(QPen(QColor("#a7bcff"), 1));
    painter.drawLine(QPointF(cursor, 7), QPointF(cursor, height()));
    QPolygonF marker;
    marker << QPointF(cursor - 5, 2) << QPointF(cursor + 5, 2) << QPointF(cursor, 9);
    painter.setBrush(QColor("#a7bcff"));
    painter.drawPolygon(marker);
}

int TimelineView::frameAt(int x) const {
    const int laneWidth = std::max(1, width() - TrackLabelWidth - RightMargin);
    const auto position = int(std::lround(double(x - TrackLabelWidth) * frameCount_ / laneWidth));
    return std::clamp(position, 0, frameCount_ - 1);
}

void TimelineView::seekAt(int x) {
    if (frameCount_ && seek) seek(frameAt(x));
}

void TimelineView::mousePressEvent(QMouseEvent *event) {
    if (!frameCount_ || event->button() != Qt::LeftButton || event->pos().x() < TrackLabelWidth)
        return;
    if (event->pos().y() >= RulerHeight) {
        const auto row = (event->pos().y() - RulerHeight) / TrackHeight;
        selected_.clear();
        if (row < int(tracks_.size())) {
            for (const auto &clip : tracks_[row].clips) {
                if (event->pos().x() >= frameX(clip.start) && event->pos().x() < frameX(clip.end)) {
                    selected_ = clip.id;
                    selectionLocked_ = tracks_[row].locked;
                    break;
                }
            }
        }
        update();
        if (selectionChanged) selectionChanged();
    }
    seekAt(event->pos().x());
}

void TimelineView::mouseMoveEvent(QMouseEvent *event) {
    if (event->buttons() & Qt::LeftButton)
        seekAt(event->pos().x());
}
