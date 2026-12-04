#include "timeline.h"

#include <QApplication>
#include <QContextMenuEvent>
#include <QJsonArray>
#include <QSet>
#include <QMouseEvent>
#include <QPainter>
#include <QWheelEvent>

#include <algorithm>
#include <cmath>
#include <limits>
#include <utility>

namespace {
constexpr int TrackLabelWidth = 53;
constexpr int RightMargin = 18;
constexpr int MinimumVisibleFrames = 8;
constexpr int MarkerTop = 27;
constexpr int RulerHeight = 42;
constexpr int TrackHeight = 37;

QColor markerColor(const QString &tint) {
    if (tint == "white") return QColor("#ededea");
    if (tint == "green") return QColor("#6cc08b");
    if (tint == "blue") return QColor("#5b9bf0");
    if (tint == "purple") return QColor("#b07cf0");
    if (tint == "red") return QColor("#f0503c");
    return QColor("#f2b33d");
}
}

TimelineView::TimelineView(QWidget *parent) : QWidget(parent) {
    setObjectName("timelineView");
    setAccessibleName(tr("Timeline"));
    setToolTip(tr("Drag from an empty part of the timeline to select clips. Shift-click to extend the selection. Shift-drag a clip to move it."));
    setFocusPolicy(Qt::StrongFocus);
    setMouseTracking(true);
    setMinimumHeight(130);
    dragScroll_.setInterval(16);
    connect(&dragScroll_, &QTimer::timeout, this, &TimelineView::scrollWhileDragging);
}

void TimelineView::setProject(int frameCount, double frameRate, std::vector<TimelineTrack> tracks,
                              std::vector<TimelineMarker> markers) {
    hasProject_ = true;
    frameCount_ = frameCount;
    wheelFrameRemainder_ = 0;
    fps_ = frameRate;
    position_ = 0;
    skimPosition_.reset();
    tracks_ = std::move(tracks);
    QSet<QString> used;
    for (const auto &track : tracks_)
        for (const auto &clip : track.clips)
            if (!clip.waveformKey.isEmpty()) used.insert(clip.waveformKey);
    for (auto it = waveforms_.begin(); it != waveforms_.end(); ) {
        if (!used.contains(it.key())) it = waveforms_.erase(it);
        else ++it;
    }
    markers_ = std::move(markers);
    dragScroll_.stop();
    scrubbing_ = false;
    drag_.reset();
    edgeDrag_.reset();
    markerDrag_.reset();
    marquee_.reset();
    rangeDrag_.reset();
    snapLine_.reset();
    selection_.clear();
    highlightedClips_.clear();
    selectionLocked_ = false;
    setMinimumHeight(std::max(130, RulerHeight + int(tracks_.size()) * TrackHeight + 12));
    setFirstVisibleFrame(firstVisibleFrame_);
}

QList<QPair<QString, QString>> TimelineView::missingWaveforms() const {
    QList<QPair<QString, QString>> missing;
    QSet<QString> queued;
    for (const auto &track : tracks_) {
        if (track.video) continue;
        for (const auto &clip : track.clips) {
            if (clip.waveformKey.isEmpty() || waveforms_.contains(clip.waveformKey) || queued.contains(clip.waveformKey))
                continue;
            queued.insert(clip.waveformKey);
            missing.append({clip.id, clip.waveformKey});
            if (missing.size() == 4) return missing;
        }
    }
    return missing;
}

void TimelineView::receiveWaveforms(const QList<QPair<QString, QString>> &batch, const QJsonObject &peaks) {
    for (const auto &request : batch) {
        QVector<int> values;
        for (const auto &point : peaks.value(request.second).toArray())
            values.append(std::clamp(point.toInt(), 0, 255));
        waveforms_.insert(request.second, std::move(values));
    }
    update();
}

void TimelineView::setPosition(int frame) {
    position_ = frame;
    update();
}

void TimelineView::setSkimPosition(std::optional<int> frame) {
    const auto redraw = [this](std::optional<int> position) {
        if (!position) return;
        const auto x = frameX(*position);
        if (x >= TrackLabelWidth && x < width()) update(int(x) - 1, 0, 3, height());
    };
    redraw(skimPosition_);
    skimPosition_ = frame;
    redraw(skimPosition_);
}

void TimelineView::setRange(int start, int end) {
    if (in_ != start || out_ != end) rangeDrag_.reset();
    in_ = start;
    out_ = end;
    update();
}

void TimelineView::zoom(double factor) {
    if (!frameCount_) return;
    const int before = visibleFrames();
    const int minimum = std::min(MinimumVisibleFrames, frameCount_);
    const int after = qRound(std::clamp(before / factor, double(minimum), double(frameCount_)));
    if (after == before) return;
    const double playhead = double(position_ - firstVisibleFrame_) / before;
    const double anchor = playhead >= 0 && playhead <= 1 ? playhead : 0.5;
    zoomedFrames_ = after == frameCount_ ? 0 : after;
    wheelFrameRemainder_ = 0;
    setFirstVisibleFrame(qRound(position_ - anchor * after));
}

void TimelineView::zoomToFit() {
    zoomedFrames_ = 0;
    wheelFrameRemainder_ = 0;
    setFirstVisibleFrame(0);
}

void TimelineView::setFirstVisibleFrame(int frame) {
    const int visible = visibleFrames();
    firstVisibleFrame_ = std::clamp(frame, 0, frameCount_ - visible);
    if (viewChanged) viewChanged(firstVisibleFrame_, visible, frameCount_);
    update();
}

const TimelineClip *TimelineView::selectedClipOfKind(bool video, bool includeLocked) const {
    if (selection_.size() != 1 || (selectionLocked_ && !includeLocked)) return nullptr;
    for (const auto &track : tracks_) {
        if (track.video != video) continue;
        for (const auto &clip : track.clips) {
            if (clip.id == selection_.front()) return &clip;
        }
    }
    return nullptr;
}

bool TimelineView::canCloseAllGaps() const {
    if (hasMultipleClipGroups()) return false;
    for (const auto &track : tracks_) {
        if (track.locked) continue;
        if (!selection_.isEmpty() && std::none_of(track.clips.begin(), track.clips.end(),
                                                 [&](const auto &clip) { return clip.id == selection_.front(); })) continue;
        const auto gap = std::adjacent_find(track.clips.begin(), track.clips.end(),
                                            [](const auto &a, const auto &b) { return a.end < b.start; });
        if (gap != track.clips.end()) return true;
    }
    return false;
}

bool TimelineView::canRippleTrim(int frame) const {
    if (hasMultipleClipGroups()) return false;
    return std::any_of(tracks_.begin(), tracks_.end(), [=](const auto &track) {
        return !track.locked && std::any_of(track.clips.begin(), track.clips.end(),
                                           [=](const auto &clip) { return clip.start < frame && frame < clip.end; });
    });
}

void TimelineView::clearSelection() {
    dragScroll_.stop();
    scrubbing_ = false;
    if (drag_) drag_->canceled = true;
    edgeDrag_.reset();
    markerDrag_.reset();
    marquee_.reset();
    rangeDrag_.reset();
    snapLine_.reset();
    selectClips({});
}

void TimelineView::selectClip(const QString &id) {
    selectClips({id});
}

void TimelineView::selectAll() {
    QStringList clips;
    for (const auto &track : tracks_) {
        if (track.locked) continue;
        for (const auto &clip : track.clips) clips.append(clip.id);
    }
    selectClips(clips);
}

void TimelineView::selectClips(const QStringList &ids) {
    const QSet<QString> requested(ids.cbegin(), ids.cend());
    QStringList roots;
    QSet<QString> links;
    QSet<QString> highlights;
    bool locked = false;
    for (const auto &track : tracks_) {
        for (const auto &clip : track.clips) {
            if (!requested.contains(clip.id) || (track.locked && requested.size() != 1)) continue;
            highlights.insert(clip.id);
            const auto link = clip.linkId.toLower();
            if (!link.isEmpty() && links.contains(link)) continue;
            roots.append(clip.id);
            if (track.locked) locked = true;
            else if (!link.isEmpty()) links.insert(link);
        }
    }
    if (!links.isEmpty()) {
        for (const auto &track : tracks_) {
            if (track.locked) continue;
            for (const auto &clip : track.clips)
                if (links.contains(clip.linkId.toLower())) highlights.insert(clip.id);
        }
    }
    const bool changed = selection_ != roots || selectionLocked_ != locked;
    selection_ = std::move(roots);
    highlightedClips_ = std::move(highlights);
    selectionLocked_ = locked;
    update();
    if (changed && selectionChanged) selectionChanged();
}

void TimelineView::toggleClip(const TimelineClip &clip) {
    auto roots = selectionLocked_ ? QStringList() : selection_;
    if (highlightedClips_.contains(clip.id)) {
        roots.removeAll(clip.id);
        if (!clip.linkId.isEmpty()) {
            for (const auto &track : tracks_)
                for (const auto &partner : track.clips)
                    if (partner.linkId.compare(clip.linkId, Qt::CaseInsensitive) == 0) roots.removeAll(partner.id);
        }
    } else {
        roots.append(clip.id);
    }
    selectClips(roots);
}

int TimelineView::visibleFrames() const {
    return zoomedFrames_ ? std::min(zoomedFrames_, frameCount_) : frameCount_;
}

int TimelineView::laneWidth() const {
    return std::max(1, width() - TrackLabelWidth - RightMargin);
}

double TimelineView::frameX(double frame) const {
    return TrackLabelWidth + (frame - firstVisibleFrame_) * laneWidth() / std::max(1, visibleFrames());
}

double TimelineView::frameAt(int x) const {
    return firstVisibleFrame_ + horizontalFrames(x - TrackLabelWidth);
}

void TimelineView::paintEvent(QPaintEvent *) {
    QPainter painter(this);
    painter.fillRect(rect(), QColor("#171d28"));
    if (!hasProject_) {
        painter.setPen(QColor("#8591a5"));
        painter.drawText(rect(), Qt::AlignCenter, tr("No timeline open"));
        return;
    }

    painter.fillRect(QRect(0, 0, width(), RulerHeight), QColor("#202838"));
    const QRect lanes(TrackLabelWidth, 0, width() - TrackLabelWidth, height());
    const auto clipPaintBounds = QRectF(lanes).adjusted(-6, 0, 6, 0);
    const int lastVisibleFrame = firstVisibleFrame_ + visibleFrames();
    if (frameCount_) {
        painter.setClipRect(lanes);
        const int labelCount = std::max(1, laneWidth() / 100);
        const int framesPerLabel = std::max(1, int(std::ceil(double(visibleFrames()) / labelCount)));
        const int wholeSecond = std::max(1, int(std::lround(fps_)));
        const qint64 tick = framesPerLabel < wholeSecond ? framesPerLabel
            : ((qint64(framesPerLabel) + wholeSecond - 1) / wholeSecond) * wholeSecond;
        const qint64 firstTick = ((qint64(firstVisibleFrame_) + tick - 1) / tick) * tick;
        for (qint64 frame = firstTick; frame < frameCount_ && frame <= lastVisibleFrame; frame += tick) {
            const int x = int(frameX(frame));
            painter.setPen(QColor("#a6b2c5"));
            painter.drawText(QRect(x + 5, 0, 90, RulerHeight - 4), Qt::AlignVCenter,
                             tr("%1 s").arg(frame / fps_, 0, 'f', 2));
            painter.setPen(QColor("#303b4e"));
            painter.drawLine(x, RulerHeight - 5, x, height());
        }
        painter.setClipping(false);
    }

    const QFontMetrics metrics = painter.fontMetrics();
    int y = RulerHeight;
    for (const auto &track : tracks_) {
        painter.fillRect(QRect(0, y, TrackLabelWidth - 1, TrackHeight - 1), QColor("#202838"));
        painter.setPen(QColor(track.solo ? "#aee8ce" : track.enabled ? "#c1cada" : "#8792a4"));
        const auto name = QString("%1%2").arg(track.video ? "V" : "A").arg(track.number);
        painter.drawText(QRect(0, y, TrackLabelWidth, TrackHeight), Qt::AlignCenter, name);
        if (track.locked) {
            painter.setPen(Qt::NoPen);
            painter.setBrush(QColor("#e6c486"));
            painter.drawEllipse(QPoint(TrackLabelWidth - 7, y + TrackHeight / 2), 2, 2);
        }
        painter.setClipRect(lanes);
        for (const auto &clip : track.clips) {
            if (clip.end <= firstVisibleFrame_ || clip.start > lastVisibleFrame) continue;
            const double x = frameX(clip.start);
            const QRectF block(x, y + 4, std::max(1.0, frameX(clip.end) - x - 2), TrackHeight - 8);
            painter.setPen(highlightedClips_.contains(clip.id) ? QPen(QColor("#c8d9ff"), 2) : Qt::NoPen);
            QColor color(track.video ? "#354e86" : "#205647");
            if (!track.enabled) color = QColor("#303a4a");
            if (clip.offline) color = QColor("#593f33");
            painter.setBrush(color);
            painter.drawRoundedRect(block.intersected(clipPaintBounds), 4, 4);
            const auto samples = waveforms_.constFind(clip.waveformKey);
            const bool hasWaveform = !track.video && samples != waveforms_.cend() && !samples->isEmpty()
                && block.width() >= 6;
            if (hasWaveform) {
                const int columns = std::min(int(samples->size()), std::max(1, int(block.width()) - 4));
                const double pitch = (block.width() - 4) / columns;
                const double bottom = block.bottom() - 3;
                painter.setPen(QColor(track.enabled ? "#7cc5ae" : "#748396"));
                for (int column = 0; column < columns; ++column) {
                    const auto begin = samples->cbegin() + column * samples->size() / columns;
                    const auto end = samples->cbegin() + (column + 1) * samples->size() / columns;
                    const int peak = *std::max_element(begin, end);
                    if (peak == 0) continue;
                    const double position = block.left() + 2 + (column + 0.5) * pitch;
                    const double height = 1 + 10 * std::sqrt(peak / 255.0);
                    painter.drawLine(QPointF(position, bottom), QPointF(position, bottom - height));
                }
            }
            const auto labelBox = block.intersected(QRectF(lanes));
            if (labelBox.width() > 17) {
                painter.setPen(QColor("#e6edf8"));
                auto name = clip.name;
                if (clip.frozen) name = tr("%1 (freeze)").arg(name);
                if (clip.reversed) name = tr("%1 (reversed)").arg(name);
                if (clip.speed != 1) name = tr("%1 (%2%)").arg(name).arg(clip.speed * 100, 0, 'g', 6);
                const auto label = metrics.elidedText(name, Qt::ElideRight, int(labelBox.width()) - 14);
                painter.drawText(labelBox.adjusted(7, 0, -7, hasWaveform ? -11 : 0), Qt::AlignVCenter, label);
            }
        }
        painter.setClipping(false);
        painter.setPen(QColor("#293446"));
        painter.drawLine(0, y + TrackHeight - 1, width(), y + TrackHeight - 1);
        y += TrackHeight;
    }

    painter.setClipRect(lanes);
    for (const auto &marker : markers_) {
        const int position = markerDrag_ && markerDrag_->id == marker.id ? markerDrag_->target : marker.frame;
        if (position > frameCount_) continue;
        const auto x = frameX(position);
        QPolygonF flag;
        flag << QPointF(x - 5, MarkerTop) << QPointF(x + 5, MarkerTop)
             << QPointF(x + 5, RulerHeight - 7) << QPointF(x, RulerHeight - 2)
             << QPointF(x - 5, RulerHeight - 7);
        painter.setPen(Qt::NoPen);
        painter.setBrush(markerColor(marker.tint));
        painter.drawPolygon(flag);
    }

    if (!frameCount_) {
        painter.setPen(QColor("#8591a5"));
        painter.drawText(rect().adjusted(TrackLabelWidth, RulerHeight, 0, 0), Qt::AlignCenter,
                         tr("No clips on the timeline"));
        return;
    }

    const int rangeIn = rangeDrag_ && rangeDrag_->inPoint ? rangeDrag_->target : in_;
    const int rangeOut = rangeDrag_ && !rangeDrag_->inPoint ? rangeDrag_->target : out_;
    const int rangeStart = std::max(0, rangeIn), rangeEnd = rangeOut < 0 ? frameCount_ : rangeOut;
    if ((rangeIn >= 0 || rangeOut >= 0) && rangeStart < rangeEnd) {
        const double left = frameX(rangeStart), right = frameX(rangeEnd);
        painter.fillRect(QRectF(left, 0, right - left, height()).intersected(QRectF(lanes)), QColor(153, 182, 255, 33));
        painter.setPen(QPen(QColor("#a7bcff"), 1));
        painter.drawLine(QPointF(left, 0), QPointF(left, height()));
        painter.drawLine(QPointF(right, 0), QPointF(right, height()));
        if (rangeIn >= 0) painter.drawLine(QPointF(left, 21), QPointF(left + 7, 21));
        if (rangeOut >= 0) painter.drawLine(QPointF(right - 7, 21), QPointF(right, 21));
    }
    if (marquee_ && marquee_->active) {
        painter.setPen(QPen(QColor("#a7bcff"), 1));
        painter.setBrush(QColor(153, 182, 255, 52));
        painter.drawRect(marquee_->bounds.intersected(QRectF(lanes)));
    }
    if (drag_ && drag_->active && !drag_->canceled) {
        const auto &drag = *drag_;
        painter.setPen(QPen(QColor(drag.valid ? "#c8d9ff" : "#f0a3a3"), 1, Qt::DashLine));
        painter.setBrush(drag.valid ? QColor(153, 182, 255, 90) : QColor(224, 107, 107, 65));
        const double shift = drag.target - drag.start;
        for (int row = 0; row < int(tracks_.size()); ++row) {
            const auto target = movedRow(row);
            const int top = RulerHeight + (target >= 0 ? target : row) * TrackHeight + 4;
            for (const auto &clip : tracks_[row].clips) {
                if (!highlightedClips_.contains(clip.id)) continue;
                const double left = frameX(clip.start + shift);
                const double width = frameX(clip.end + shift) - left;
                const QRectF ghost(left, top, std::max(1.0, width - 2), TrackHeight - 8);
                painter.drawRoundedRect(ghost.intersected(clipPaintBounds), 4, 4);
            }
        }
        const double left = frameX(drag.target);
        painter.drawLine(QPointF(left, 1), QPointF(left, height()));
    }
    if (edgeDrag_ && edgeDrag_->active) {
        const double edge = frameX(edgeDrag_->edge + edgeDrag_->offset);
        painter.setPen(QPen(QColor("#c8d9ff"), 2, Qt::DashLine));
        painter.drawLine(QPointF(edge, RulerHeight), QPointF(edge, height()));
        if (hasMultipleClipGroups()) {
            for (int row = 0; row < int(tracks_.size()); ++row) {
                const int top = RulerHeight + row * TrackHeight;
                for (const auto &clip : tracks_[row].clips) {
                    if (!highlightedClips_.contains(clip.id)) continue;
                    const double x = frameX((edgeDrag_->head ? clip.start : clip.end) + double(edgeDrag_->offset));
                    painter.drawLine(QPointF(x, top + 4), QPointF(x, top + TrackHeight - 4));
                }
            }
        }
    }
    if (snapLine_) {
        const double target = frameX(*snapLine_);
        painter.setPen(QPen(QColor("#f2b33d"), 1));
        painter.drawLine(QPointF(target, 0), QPointF(target, height()));
    }
    const auto cursor = frameX(position_);
    painter.setPen(QPen(QColor("#a7bcff"), 1));
    painter.drawLine(QPointF(cursor, 7), QPointF(cursor, height()));
    QPolygonF marker;
    marker << QPointF(cursor - 5, 2) << QPointF(cursor + 5, 2) << QPointF(cursor, 9);
    painter.setBrush(QColor("#a7bcff"));
    painter.drawPolygon(marker);
    if (skimPosition_) {
        const auto x = frameX(*skimPosition_);
        painter.setPen(QColor("#f0503c"));
        painter.drawLine(QPointF(x, 0), QPointF(x, height()));
    }
}

double TimelineView::horizontalFrames(int distance) const {
    return double(distance) * visibleFrames() / laneWidth();
}

double TimelineView::snapAdjustment(const QVector<double> &candidates, Qt::KeyboardModifiers modifiers,
                                    int pixels, bool includePlayhead, const QString &excludedMarker,
                                    const QSet<QString> *excludedClips) {
    snapLine_.reset();
    if (snapping_ == modifiers.testFlag(Qt::ControlModifier)) return 0;
    double best = horizontalFrames(pixels);
    double adjustment = 0;
    const auto consider = [&](int target) {
        if (target < 0 || target > frameCount_) return;
        for (const auto candidate : candidates) {
            const double difference = target - candidate;
            if (std::abs(difference) <= best && (!snapLine_ || std::abs(difference) < best)) {
                best = std::abs(difference);
                adjustment = difference;
                snapLine_ = target;
            }
        }
    };
    consider(0);
    for (const auto &marker : markers_) if (marker.id != excludedMarker) consider(marker.frame);
    if (!rangeDrag_ || !rangeDrag_->inPoint) consider(in_);
    if (!rangeDrag_ || rangeDrag_->inPoint) consider(out_);
    if (includePlayhead) consider(position_);
    for (const auto &track : tracks_) {
        for (const auto &clip : track.clips) {
            if (excludedClips && excludedClips->contains(clip.id)) continue;
            consider(clip.start);
            consider(clip.end);
        }
    }
    return adjustment;
}

void TimelineView::seekAt(int x, Qt::KeyboardModifiers modifiers) {
    if (!frameCount_ || !seek) return;
    const double candidate = frameAt(x);
    const double target = candidate + snapAdjustment({candidate}, modifiers, 6, false);
    const int frame = qRound(std::clamp(target, 0.0, double(frameCount_ - 1)));
    seek(frame);
    if (scrubAudio) scrubAudio(frame);
    update();
}

void TimelineView::updateDrag(const QPoint &point, Qt::KeyboardModifiers modifiers) {
    if (!drag_ || drag_->canceled) return;
    const auto delta = point - drag_->press;
    if (!drag_->active && delta.manhattanLength() < QApplication::startDragDistance()) return;
    if (!drag_->active && !drag_->group) selectClip(drag_->anchor);
    drag_->active = true;
    drag_->targetRow = rowAt(point.y());
    drag_->valid = movedRow(drag_->row) >= 0;
    const double shift = frameAt(point.x()) - drag_->pressFrame;
    QVector<double> edges;
    int earliest = drag_->start;
    for (int row = 0; row < int(tracks_.size()); ++row) {
        for (const auto &clip : tracks_[row].clips) {
            if (!highlightedClips_.contains(clip.id)) continue;
            edges << clip.start + shift << clip.end + shift;
            if (drag_->group) {
                earliest = std::min(earliest, clip.start);
                if (movedRow(row) < 0) drag_->valid = false;
            }
        }
    }
    const double candidate = drag_->start + shift + snapAdjustment(edges, modifiers, 8, true, {}, &highlightedClips_);
    const double position = std::clamp(candidate, double(drag_->start - earliest), double(frameCount_));
    if (position != candidate) snapLine_.reset();
    drag_->target = qRound(position);
    update();
}

int TimelineView::movedRow(int row) const {
    const auto &drag = *drag_;
    const bool kind = tracks_[drag.row].video;
    if (tracks_[row].video != kind || (!drag.group && row != drag.row)) return row;
    if (drag.targetRow < 0 || tracks_[drag.targetRow].video != kind) return -1;
    const int target = row + drag.targetRow - drag.row;
    if (target < 0 || target >= int(tracks_.size()) || tracks_[target].video != kind || tracks_[target].locked)
        return -1;
    return target;
}

void TimelineView::updateMarquee(const QPoint &point) {
    auto &box = *marquee_;
    if (!box.active && (point - box.press).manhattanLength() < QApplication::startDragDistance()) return;
    box.active = true;
    const int x = std::clamp(point.x(), TrackLabelWidth, TrackLabelWidth + laneWidth());
    const int y = std::clamp(point.y(), RulerHeight, height());
    const double origin = frameX(box.firstFrame);
    box.bounds = QRectF(std::min(origin, double(x)), std::min(box.press.y(), y),
                        std::max(1.0, std::abs(origin - x)), std::max(1, std::abs(box.press.y() - y)));
    auto hits = box.base;
    for (int row = 0; row < int(tracks_.size()); ++row) {
        const auto &track = tracks_[row];
        const int top = RulerHeight + row * TrackHeight + 4;
        const int clipHeight = TrackHeight - 8;
        if (track.locked || box.bounds.top() >= top + clipHeight || box.bounds.bottom() <= top) continue;
        for (const auto &clip : track.clips) {
            const double left = frameX(clip.start);
            const QRectF bounds(left, top, std::max(1.0, frameX(clip.end) - left - 2), clipHeight);
            if (box.bounds.intersects(bounds)) hits.append(clip.id);
        }
    }
    selectClips(hits);
}

void TimelineView::updateEdgeDrag(int x, Qt::KeyboardModifiers modifiers) {
    auto &drag = *edgeDrag_;
    if (!drag.active && std::abs(x - drag.pressX) < QApplication::startDragDistance()) return;
    drag.active = true;
    const double shift = frameAt(x) - drag.pressFrame;
    const double candidate = drag.edge + shift;
    QVector<double> candidates{candidate};
    int earliest = drag.edge;
    int shortest = drag.length;
    if (hasMultipleClipGroups()) {
        for (const auto &track : tracks_) {
            for (const auto &clip : track.clips) {
                if (!highlightedClips_.contains(clip.id)) continue;
                earliest = std::min(earliest, clip.start);
                shortest = std::min(shortest, clip.end - clip.start);
                candidates << (drag.head ? clip.start : clip.end) + shift;
            }
        }
    }
    const auto adjust = snapAdjustment(candidates, modifiers, 8, true, {}, &highlightedClips_);
    const int limit = std::numeric_limits<int>::max();
    const int offset = qRound(std::clamp(candidate + adjust - drag.edge, -double(limit), double(limit - drag.edge)));
    drag.offset = drag.head ? std::min(stickyEdges_ ? offset : std::max(offset, -earliest), shortest - 1)
                            : std::max(offset, 1 - shortest);
    if (drag.offset != offset) snapLine_.reset();
    update();
}

int TimelineView::rowAt(int y) const {
    if (y < RulerHeight) return -1;
    const int row = (y - RulerHeight) / TrackHeight;
    return row < int(tracks_.size()) ? row : -1;
}

const TimelineClip *TimelineView::clipAt(int row, int x) const {
    if (row < 0 || x < TrackLabelWidth) return nullptr;
    for (const auto &clip : tracks_[row].clips) {
        const auto left = frameX(clip.start);
        if (x >= left && x < std::max(left + 1, frameX(clip.end))) return &clip;
    }
    return nullptr;
}

std::optional<bool> TimelineView::trimEdgeAt(const TimelineClip &clip, int x) const {
    const double left = frameX(clip.start);
    const double right = frameX(clip.end);
    const double grip = std::min(6.0, (right - left) / 3);
    if (x - left <= grip) return true;
    if (right - x <= grip) return false;
    return {};
}

const TimelineMarker *TimelineView::markerAt(const QPoint &point) const {
    if (point.x() < TrackLabelWidth || point.y() < MarkerTop || point.y() >= RulerHeight) return nullptr;
    const TimelineMarker *closest = nullptr;
    double distance = 7;
    for (const auto &marker : markers_) {
        const auto offset = std::abs(frameX(marker.frame) - point.x());
        if (marker.frame <= frameCount_ && offset < distance) {
            closest = &marker;
            distance = offset;
        }
    }
    return closest;
}

std::optional<bool> TimelineView::rangeEdgeAt(const QPoint &point) const {
    if (!moveRangeEdge || !frameCount_ || point.x() < TrackLabelWidth || point.y() >= RulerHeight
        || std::abs(frameX(position_) - point.x()) <= 6) return {};
    if (std::max(0, in_) >= (out_ < 0 ? frameCount_ : out_)) return {};
    const double toIn = in_ >= 0 ? std::abs(frameX(in_) - point.x()) : 6.0;
    const double toOut = out_ >= 0 ? std::abs(frameX(out_) - point.x()) : 6.0;
    if (std::min(toIn, toOut) >= 6) return {};
    return toIn <= toOut;
}

void TimelineView::updateRangeDrag(int x, Qt::KeyboardModifiers modifiers) {
    const double value = frameAt(x);
    const double snapped = value + snapAdjustment({value}, modifiers, 6, true);
    const int minimum = rangeDrag_->inPoint ? 0 : std::max(0, in_) + 1;
    const int end = out_ < 0 ? frameCount_ : out_;
    const int maximum = rangeDrag_->inPoint ? end - 1 : frameCount_;
    rangeDrag_->target = qRound(std::clamp(snapped, double(minimum), double(maximum)));
    if (snapped < minimum || snapped > maximum) snapLine_.reset();
    update();
}

void TimelineView::updateMarkerDrag(const QPoint &point, Qt::KeyboardModifiers modifiers) {
    if (!markerDrag_->active && (point - markerDrag_->press).manhattanLength() < QApplication::startDragDistance()) return;
    markerDrag_->active = true;
    const double candidate = markerDrag_->start + frameAt(point.x()) - markerDrag_->pressFrame;
    const auto adjust = snapAdjustment({candidate}, modifiers, 6, true, markerDrag_->id);
    markerDrag_->target = qRound(std::clamp(candidate + adjust, 0.0, double(frameCount_)));
    update();
}

void TimelineView::contextMenuEvent(QContextMenuEvent *event) {
    if (const auto *marker = markerAt(event->pos()); marker && editMarker) {
        editMarker(marker->id);
        return;
    }
    const int row = rowAt(event->pos().y());
    if (row < 0 || !trackMenu) return;
    const auto &track = tracks_[row];
    int gap = -1;
    if (event->pos().x() >= TrackLabelWidth && frameCount_ > 0) {
        const int frame = qRound(std::clamp(frameAt(event->pos().x()), 0.0, double(frameCount_)));
        const auto next = std::find_if(track.clips.begin(), track.clips.end(),
                                       [=](const auto &clip) { return clip.end > frame; });
        if (frame >= 0 && frame < frameCount_ && next != track.clips.end() && next->start > frame) gap = frame;
    }
    trackMenu(track, event->globalPos(), gap);
}

void TimelineView::mousePressEvent(QMouseEvent *event) {
    if (event->button() != Qt::LeftButton) return;
    if (skim) skim(std::nullopt);
    if (const auto *marker = markerAt(event->pos())) {
        markerDrag_ = MarkerDrag{marker->id, marker->frame, marker->frame, event->pos(), frameAt(event->pos().x())};
        return;
    }
    if (const auto edge = rangeEdgeAt(event->pos())) {
        rangeDrag_ = RangeDrag{*edge, *edge ? in_ : out_};
        return;
    }
    const int row = rowAt(event->pos().y());
    if (event->pos().x() < TrackLabelWidth) {
        if (row >= 0 && trackMenu) trackMenu(tracks_[row], mapToGlobal(event->pos()), -1);
        return;
    }
    if (!hasProject_) return;
    if (event->pos().y() >= RulerHeight) {
        const bool extend = event->modifiers().testFlag(Qt::ShiftModifier);
        if (const auto *clip = clipAt(row, event->pos().x())) {
            const bool locked = tracks_[row].locked;
            const bool group = hasMultipleClipGroups() && highlightedClips_.contains(clip->id);
            const auto edge = trimEdgeAt(*clip, event->pos().x());
            if (locked && extend) return;
            if (!locked && (extend || (group && !edge))) {
                drag_ = ClipDrag{clip->id, row, clip->start, event->pos(), frameAt(event->pos().x()),
                                 clip->start, row, group, extend};
                return;
            }
            if (!group) selectClip(clip->id);
            if (!locked && trimSelection && edge)
                edgeDrag_ = EdgeDrag{*edge, *edge ? clip->start : clip->end, clip->end - clip->start,
                                     event->pos().x(), frameAt(event->pos().x())};
        } else {
            if (!extend || selectionLocked_) selectClips({});
            marquee_ = MarqueeDrag{event->pos(), frameAt(event->pos().x()), selection_, {}};
            return;
        }
    }
    if (!edgeDrag_) {
        scrubbing_ = true;
        seekAt(event->pos().x(), event->modifiers());
    }
}

void TimelineView::mouseMoveEvent(QMouseEvent *event) {
    if (!(event->buttons() & Qt::LeftButton)) {
        dragScroll_.stop();
        const int row = rowAt(event->pos().y());
        const auto *clip = clipAt(row, event->pos().x());
        if ((trimSelection && clip && !tracks_[row].locked && trimEdgeAt(*clip, event->pos().x()))
            || (!markerAt(event->pos()) && rangeEdgeAt(event->pos())))
            setCursor(Qt::SizeHorCursor);
        else
            unsetCursor();
        if (skim) {
            const int x = event->pos().x();
            if (frameCount_ && x >= TrackLabelWidth && x <= TrackLabelWidth + laneWidth())
                skim(qRound(std::clamp(frameAt(x), 0.0, double(frameCount_ - 1))));
            else
                skim(std::nullopt);
        }
        return;
    }
    dragPoint_ = event->pos();
    dragModifiers_ = event->modifiers();
    updatePointerDrag(dragPoint_, dragModifiers_);
    const auto step = dragScrollStep(dragPoint_.x());
    if (step == 0) dragScroll_.stop();
    else if (!dragScroll_.isActive()) dragScroll_.start();
}

void TimelineView::updatePointerDrag(const QPoint &point, Qt::KeyboardModifiers modifiers) {
    if (markerDrag_) updateMarkerDrag(point, modifiers);
    else if (rangeDrag_) updateRangeDrag(point.x(), modifiers);
    else if (edgeDrag_) updateEdgeDrag(point.x(), modifiers);
    else if (drag_) updateDrag(point, modifiers);
    else if (marquee_) updateMarquee(point);
    else if (scrubbing_) seekAt(point.x(), modifiers);
}

int TimelineView::dragScrollStep(int x) const {
    if (!(scrubbing_ || rangeDrag_ || (markerDrag_ && markerDrag_->active) || (edgeDrag_ && edgeDrag_->active)
          || (drag_ && drag_->active && !drag_->canceled) || (marquee_ && marquee_->active))) return 0;
    const int margin = std::min(26, laneWidth() / 3);
    const int left = TrackLabelWidth + margin;
    const int right = TrackLabelWidth + laneWidth() - margin;
    const int maxFirst = frameCount_ - visibleFrames();
    const auto frames = [this](int depth) {
        return std::max(1, qRound(horizontalFrames(std::min(34, depth / 2 + 4))));
    };
    if (x > right) return std::min(maxFirst - firstVisibleFrame_, frames(x - right));
    if (x < left) return -std::min(firstVisibleFrame_, frames(left - x));
    return 0;
}

void TimelineView::scrollWhileDragging() {
    const int step = dragScrollStep(dragPoint_.x());
    if (!step) {
        dragScroll_.stop();
        return;
    }
    setFirstVisibleFrame(firstVisibleFrame_ + step);
    updatePointerDrag(dragPoint_, dragModifiers_);
}

void TimelineView::leaveEvent(QEvent *event) {
    if (skim) skim(std::nullopt);
    QWidget::leaveEvent(event);
}

void TimelineView::wheelEvent(QWheelEvent *event) {
    const auto pixels = event->pixelDelta();
    const auto angle = event->angleDelta();
    if (event->modifiers().testFlag(Qt::ControlModifier)) {
        const double delta = pixels.isNull() ? double(angle.y()) / 120 : double(pixels.y()) / 60;
        if (delta) zoom(std::pow(1.5, delta));
        event->accept();
        return;
    }

    const auto movement = pixels.isNull() ? angle : pixels;
    const bool shift = event->modifiers().testFlag(Qt::ShiftModifier);
    if (!shift && (!movement.x() || std::abs(movement.y()) > std::abs(movement.x()))) {
        QWidget::wheelEvent(event);
        return;
    }
    const int x = movement.x() ? movement.x() : movement.y();
    const double distance = pixels.isNull() ? x * (64.0 / 120) : x;
    const double frames = std::clamp(wheelFrameRemainder_ - distance * visibleFrames() / laneWidth(),
                                     -double(firstVisibleFrame_), double(frameCount_ - visibleFrames() - firstVisibleFrame_));
    const int scroll = qRound(frames);
    wheelFrameRemainder_ = frames - scroll;
    if (scroll) setFirstVisibleFrame(firstVisibleFrame_ + scroll);
    event->accept();
}

void TimelineView::mouseDoubleClickEvent(QMouseEvent *event) {
    if (const auto *marker = markerAt(event->pos());
        event->button() == Qt::LeftButton && marker && editMarker) {
        markerDrag_.reset();
        snapLine_.reset();
        editMarker(marker->id);
        return;
    }
    QWidget::mouseDoubleClickEvent(event);
}

void TimelineView::mouseReleaseEvent(QMouseEvent *event) {
    if (event->button() != Qt::LeftButton) return;
    dragScroll_.stop();
    scrubbing_ = false;
    if (rangeDrag_) {
        const auto range = *rangeDrag_;
        rangeDrag_.reset();
        snapLine_.reset();
        update();
        if (moveRangeEdge && range.target != (range.inPoint ? in_ : out_)) moveRangeEdge(range.inPoint, range.target);
        return;
    }
    if (marquee_) {
        updateMarquee(event->pos());
        const bool hadBox = marquee_->active;
        marquee_.reset();
        if (!hadBox) seekAt(event->pos().x(), event->modifiers());
        snapLine_.reset();
        update();
        return;
    }
    if (markerDrag_) {
        updateMarkerDrag(event->pos(), event->modifiers());
        const auto marker = *markerDrag_;
        markerDrag_.reset();
        snapLine_.reset();
        update();
        if (marker.start != marker.target && moveMarker) moveMarker(marker.id, marker.target);
        else if (seek) seek(marker.start);
        return;
    }
    if (edgeDrag_) {
        updateEdgeDrag(event->pos().x(), event->modifiers());
        const auto drag = *edgeDrag_;
        edgeDrag_.reset();
        if (drag.offset && trimSelection) trimSelection(drag.head, drag.offset);
        else if (!drag.active) seekAt(event->pos().x(), event->modifiers());
        snapLine_.reset();
        update();
        return;
    }
    if (!drag_) {
        snapLine_.reset();
        update();
        return;
    }
    updateDrag(event->pos(), event->modifiers());
    const auto drag = *drag_;
    drag_.reset();
    snapLine_.reset();
    update();
    if (!drag.active && !drag.canceled) {
        if (!drag.toggleOnClick) seekAt(event->pos().x(), event->modifiers());
        else if (const auto *clip = clipAt(drag.row, drag.press.x())) toggleClip(*clip);
    } else if (drag.active && drag.valid && !drag.canceled && moveSelection
        && (drag.target != drag.start || drag.targetRow != drag.row)) {
        const auto track = tracks_[drag.targetRow].id;
        moveSelection(drag.target, track, drag.anchor);
    }
}
