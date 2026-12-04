#include "audio_scrubber.h"
#include "local_mcp.h"
#include "timeline.h"

#include <QActionGroup>
#include <QApplication>
#include <QBuffer>
#include <QCache>
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
#include <QAudioDevice>
#include <QAudioOutput>
#include <QMediaDevices>
#endif
#include <QCheckBox>
#include <QCloseEvent>
#include <QClipboard>
#include <QColorDialog>
#include <QComboBox>
#include <QDialog>
#include <QDialogButtonBox>
#include <QDoubleSpinBox>
#include <QCommandLineParser>
#include <QCryptographicHash>
#include <QDateTime>
#include <QDir>
#include <QFile>
#include <QFileDialog>
#include <QFileInfo>
#include <QFormLayout>
#include <QFontComboBox>
#include <QFontDatabase>
#include <QHash>
#include <QHBoxLayout>
#include <QGridLayout>
#include <QInputDialog>
#include <QImage>
#include <QKeySequenceEdit>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLabel>
#include <QLineEdit>
#include <QListWidget>
#include <QMainWindow>
#include <QMediaPlayer>
#include <QMenu>
#include <QMenuBar>
#include <QMessageBox>
#include <QPainter>
#include <QPainterPath>
#include <QMouseEvent>
#include <QPixmap>
#include <QPlainTextEdit>
#include <QProcess>
#include <QPushButton>
#include <QRegularExpressionValidator>
#include <QSaveFile>
#include <QScrollArea>
#include <QScrollBar>
#include <QSettings>
#include <QShortcut>
#include <QSignalBlocker>
#include <QSpinBox>
#include <QSplitter>
#include <QStackedWidget>
#include <QStandardPaths>
#include <QStatusBar>
#include <QTemporaryDir>
#include <QTemporaryFile>
#include <QTextBoundaryFinder>
#include <QTimer>
#include <QToolButton>
#include <QUrl>
#include <QVideoWidget>
#include <QVBoxLayout>

#include <algorithm>
#include <cmath>
#include <deque>
#include <limits>
#include <optional>
#include <utility>

namespace {

class Preview : public QWidget {
public:
    Preview() {
        setObjectName("framePreview");
        setAccessibleName(tr("Frame preview"));
        setMinimumSize(200, 140);
    }

    void showFrame(QPixmap pixmap = {}, QString message = {}) {
        pixmap_ = std::move(pixmap);
        message_ = std::move(message);
        update();
    }

protected:
    void paintEvent(QPaintEvent *) override {
        QPainter painter(this);
        painter.fillRect(rect(), QColor("#090d15"));
        if (pixmap_.isNull()) {
            painter.setPen(QColor("#a6b2c5"));
            painter.drawText(rect().adjusted(18, 8, -18, -8),
                             Qt::AlignCenter | Qt::TextWordWrap, message_);
            return;
        }
        const auto size = pixmap_.size().scaled(this->size(), Qt::KeepAspectRatio);
        const QRect target(QPoint((width() - size.width()) / 2, (height() - size.height()) / 2), size);
        painter.setRenderHint(QPainter::SmoothPixmapTransform);
        painter.drawPixmap(target, pixmap_);
    }

private:
    QPixmap pixmap_;
    QString message_;
};



class FramingPreview : public QWidget {
public:
    explicit FramingPreview(QPixmap frame) : frame_(std::move(frame)) {
        setMinimumSize(270, 155);
        setAccessibleName(tr("Output crop preview"));
    }

    void setFraming(QSize sequence, QSize output, QPointF center) {
        sequence_ = sequence;
        output_ = output;
        center_ = center;
        update();
    }

    std::function<void(QPointF)> moveCenter;

protected:
    void paintEvent(QPaintEvent *) override {
        QPainter painter(this);
        painter.fillRect(rect(), QColor("#131822"));
        const auto picture = pictureRect();
        if (!frame_.isNull()) painter.drawPixmap(picture.toRect(), frame_);
        else painter.fillRect(picture, QColor("#293449"));
        if (picture.isEmpty() || output_.isEmpty()) return;
        QSizeF fit = output_;
        fit.scale(picture.size(), Qt::KeepAspectRatio);
        const auto x = std::clamp(picture.left() + center_.x() * picture.width() - fit.width() / 2,
                                  picture.left(), std::max(picture.left(), picture.right() - fit.width()));
        const auto y = std::clamp(picture.top() + center_.y() * picture.height() - fit.height() / 2,
                                  picture.top(), std::max(picture.top(), picture.bottom() - fit.height()));
        const QRectF crop(QPointF(x, y), fit);
        QPainterPath dark;
        dark.addRect(picture);
        dark.addRect(crop);
        painter.fillPath(dark, QColor(0, 0, 0, 156));
        painter.setPen(QPen(QColor("#d5e2ff"), 1));
        painter.drawRect(crop);
    }

    void mousePressEvent(QMouseEvent *event) override {
        if (event->button() == Qt::LeftButton) reframeAt(event->pos());
    }

    void mouseMoveEvent(QMouseEvent *event) override {
        if (event->buttons().testFlag(Qt::LeftButton)) reframeAt(event->pos());
    }

private:
    QRectF pictureRect() const {
        if (sequence_.isEmpty()) return {};
        const QSize fitted = sequence_.scaled(size(), Qt::KeepAspectRatio);
        return QRectF((width() - fitted.width()) / 2.0, (height() - fitted.height()) / 2.0,
                      fitted.width(), fitted.height());
    }

    void reframeAt(QPoint point) {
        const auto bounds = pictureRect();
        if (bounds.isEmpty() || !moveCenter) return;
        moveCenter({std::clamp((point.x() - bounds.left()) / bounds.width(), 0.0, 1.0),
                    std::clamp((point.y() - bounds.top()) / bounds.height(), 0.0, 1.0)});
    }

    QPixmap frame_;
    QSize sequence_;
    QSize output_;
    QPointF center_;
};

class StereoMeter : public QWidget {
public:
    explicit StereoMeter(QWidget *parent = nullptr) : QWidget(parent) {
        setObjectName("stereoMeter");
        setAccessibleName(tr("Stereo mix peaks"));
        setToolTip(tr("Left and right peak levels during playback"));
        setFixedSize(103, 28);
    }

    void setLevels(int left = -600, int right = -600) {
        if (leftDb_ == left && rightDb_ == right) return;
        leftDb_ = left;
        rightDb_ = right;
        update();
    }

protected:
    void paintEvent(QPaintEvent *) override {
        QPainter painter(this);
        const auto draw = [&](const QString &label, int top, int level) {
            painter.setPen(QColor("#a6b2c5"));
            painter.drawText(QRect(0, top - 3, 13, 13), Qt::AlignCenter, label);
            const int available = width() - 18;
            const auto at = [=](int db) { return available * (std::clamp(db, -600, 0) + 600) / 600; };
            const int length = at(level);
            painter.fillRect(16, top, available, 6, QColor("#233044"));
            const int yellow = at(-180), red = at(-60);
            painter.fillRect(16, top, std::min(length, yellow), 6, QColor("#69bea2"));
            if (length > yellow)
                painter.fillRect(16 + yellow, top, std::min(length, red) - yellow, 6, QColor("#dfba6c"));
            if (length > red)
                painter.fillRect(16 + red, top, length - red, 6, QColor("#ed7567"));
        };
        draw(tr("L"), 5, leftDb_);
        draw(tr("R"), 17, rightDb_);
    }

private:
    int leftDb_ = -600;
    int rightDb_ = -600;
};

struct MediaEntry {
    QString id;
    QString name;
    QString path;
    int firstFrame;
    bool offline;
    QString kind;
    double duration;
    QString sourceStamp;
};

struct CaptionCue {
    int start;
    int end;
    QString id;
    QString text;
};

struct ProjectView {
    int frames = 0;
    int width = 0;
    int height = 0;
    bool hdr = false;
    double fps = 0;
    QString frameRate;
    int inPoint = -1;
    int outPoint = -1;
    int focusFrame = -1;
    QString documentHash;
    QString focusClip;
    QStringList focusClips;
    QJsonArray addedClips;
    QJsonArray importedMedia;
    QJsonObject editResult;
    bool unchangedImport = false;
    int folderCount = 0;
    int skippedImport = 0;
    QJsonObject sequenceSuggestion;
    std::optional<bool> captionsVisible;
    QJsonObject captionStyle;
    std::vector<CaptionCue> captionCues;
    std::vector<TimelineTrack> tracks;
    std::vector<TimelineMarker> markers;
    std::vector<MediaEntry> media;
};

double framesPerSecond(const QString &rate) {
    const auto parts = rate.split('/');
    if (parts.size() == 1) return parts.first().toDouble();
    if (parts.size() != 2) return 0;
    const auto divisor = parts.last().toDouble();
    return divisor > 0 ? parts.first().toDouble() / divisor : 0;
}

ProjectView decodeTimeline(const QByteArray &bytes) {
    const auto root = QJsonDocument::fromJson(bytes).object();
    ProjectView project;
    project.frames = root.value("frames").toInt();
    project.importedMedia = root.value("importedMedia").toArray();
    project.editResult = root.value("editResult").toObject();
    project.width = root.value("width").toInt();
    project.height = root.value("height").toInt();
    project.frameRate = root.value("fps").toString();
    project.hdr = root.value("hdr").toBool();
    project.fps = framesPerSecond(project.frameRate);
    if (project.frames < 0 || project.fps <= 0 || project.width <= 0 || project.height <= 0)
        return {};
    project.inPoint = root.value("inPoint").toInt(-1);
    project.outPoint = root.value("outPoint").toInt(-1);
    project.documentHash = root.value("documentHash").toString();
    project.focusFrame = root.value("focusFrame").toInt(-1);
    project.focusClip = root.value("focusClip").toString();
    for (const auto &clip : root.value("focusClips").toArray()) project.focusClips.append(clip.toString());
    project.addedClips = root.value("addedClips").toArray();
    project.unchangedImport = root.value("unchangedImport").toBool();
    project.folderCount = root.value("folderCount").toInt();
    project.skippedImport = root.value("skippedImport").toInt();
    project.sequenceSuggestion = root.value("sequenceSuggestion").toObject();
    if (root.value("captions").isObject()) {
        const auto captions = root.value("captions").toObject();
        project.captionsVisible = !captions.value("hidden").toBool();
        project.captionStyle = captions.value("style").toObject();
    }
    for (const auto &value : root.value("captionTexts").toArray()) {
        const auto caption = value.toObject();
        project.captionCues.push_back({caption.value("start").toInt(), caption.value("end").toInt(),
                                       caption.value("id").toString(), caption.value("text").toString()});
    }
    for (const auto &value : root.value("mediaAssets").toArray()) {
        const auto asset = value.toObject();
        project.media.push_back({asset.value("id").toString(), asset.value("name").toString(),
                                 asset.value("path").toString(), asset.value("firstFrame").toInt(-1),
                                 asset.value("offline").toBool(), asset.value("kind").toString(),
                                 asset.value("duration").toDouble(), asset.value("sourceStamp").toString()});
    }
    const auto tracks = root.value("displayTracks").toArray();
    for (const auto &value : tracks) {
        const auto source = value.toObject();
        TimelineTrack track{source.value("kind").toString() == "video",
                            source.value("number").toInt(), source.value("locked").toBool(),
                            source.value("removable").toBool(),
                            source.value("enabled").toBool(), source.value("hidden").toBool(),
                            source.value("muted").toBool(), source.value("solo").toBool(),
                            source.value("id").toString(), source.value("gainDB").toDouble(),
                            source.value("duckUnder").toString(), source.value("duckDB").toDouble(-12), {}};
        const auto clips = source.value("clips").toArray();
        for (const auto &value : clips) {
            const auto clip = value.toObject();
            track.clips.push_back({clip.value("start").toInt(), clip.value("end").toInt(),
                                   clip.value("id").toString(), clip.value("name").toString(),
                                   clip.value("offline").toBool(),
                                   clip.value("gainDB").toDouble(), clip.value("duration").toDouble(),
                                   clip.value("fadeIn").toDouble(), clip.value("fadeOut").toDouble(),
                                   clip.value("fadeInCurve").toString(), clip.value("fadeOutCurve").toString(),
                                   clip.value("kind").toString(), clip.value("textStyle").toObject(),
                                   clip.value("framing").toObject(), clip.value("transition").toObject(),
                                   clip.value("grade").toObject(),
                                   clip.value("hueSaturation").toObject(),
                                   clip.value("levels").toObject(),
                                   clip.value("greenScreen").toObject(),
                                   clip.value("mask").toObject(),
                                   clip.value("dropShadow").toObject(),
                                   clip.value("canTransition").toBool(),
                                   clip.value("linked").toBool(), clip.value("canMatchSequence").toBool(),
                                   clip.value("freeze").toBool(), clip.value("speed").toDouble(1),
                                   clip.value("reversed").toBool(), clip.value("ramp").toObject(),
                                   clip.value("sourceStart").toDouble(), clip.value("sourceEnd").toDouble(),
                                   clip.value("waveformKey").toString(), clip.value("linkID").toString(),
                                   clip.value("voiceIsolation").toObject(), clip.value("voiceIsolationReady").toBool(),
                                   clip.value("sourceColorMode").toString()});
        }
        project.tracks.push_back(std::move(track));
    }
    for (const auto &value : root.value("markers").toArray()) {
        const auto marker = value.toObject();
        project.markers.push_back({marker.value("id").toString(), marker.value("frame").toInt(),
                                   marker.value("name").toString(), marker.value("tint").toString()});
    }
    // Editroom stores video tracks low to high and audio tracks top to bottom.
    std::stable_sort(project.tracks.begin(), project.tracks.end(), [](const auto &a, const auto &b) {
        if (a.video != b.video) return a.video;
        return a.video ? a.number > b.number : a.number < b.number;
    });
    return project;
}

QString backendError(QProcess &process) {
    const auto error = QString::fromUtf8(process.readAllStandardError()).trimmed();
    if (error.isEmpty()) return process.errorString();
    const auto lines = error.split('\n');
    for (auto line = lines.crbegin(); line != lines.crend(); ++line) {
        if (line->startsWith("error:") && !line->contains("returned non-zero exit status"))
            return *line;
    }
    return lines.constLast();
}

enum class LoadMode { Open, New, Save, SaveAs, Edit, Import, Relink, RefreshMedia, Undo, Redo };
enum MediaItemRole { FirstFrameRole = Qt::UserRole, AssetIdRole, AssetPathRole, AssetOfflineRole,
                     AssetKindRole, AssetDurationRole, AssetSourceStampRole };

struct PlaybackSpan {
    int start;
    int end;
};

struct Revision {
    QString filename;
    int frame = 0;
    int inPoint = -1;
    int outPoint = -1;
};

class EditorWindow : public QMainWindow {
public:
    EditorWindow(QString python, QString melt, QString ffprobe = "ffprobe", QString ffmpeg = "ffmpeg")
        : python_(std::move(python)), melt_(std::move(melt)), ffprobe_(std::move(ffprobe)),
          ffmpeg_(std::move(ffmpeg)) {
        setWindowTitle(tr("Editroom"));
        resize(1080, 710);
        setMinimumSize(620, 470);
        buildUi();
        mcp_.dispatch = [this](const QString &tool, const QJsonObject &args, const auto &reply) {
            runMcpTool(tool, args, reply);
        };

        seekTimer_.setSingleShot(true);
        connect(&seekTimer_, &QTimer::timeout, this, [this] { renderFrame(); });
        timeline_->seek = [this](int frame) { seek(frame); };
        timeline_->scrubAudio = [this](int frame) { auditionTimeline(frame); };
        timeline_->skim = [this](std::optional<int> frame) {
            if (!frame) clearScrubAudition();
            setSkimFrame(frame);
        };
        timeline_->selectionChanged = [this] { updateActions(); };
        timeline_->moveSelection = [this](int frame, const QString &track, const QString &anchor) {
            editTimeline("--move-to", frame, track, anchor);
        };
        timeline_->trimSelection = [this](bool head, int offset) {
            const auto &selection = timeline_->selectedClips();
            if (!timeline_->canEditSelection()) return;
            QStringList edit{"--drag-trim", head ? "start" : "end", QString::number(offset)};
            if (selection.size() > 1) {
                if (!appendSelectionFile(edit, selection)) return;
            } else {
                edit << "--selected-clip" << selection.front();
            }
            if (stickyEdgesAction_->isChecked()) edit << "--sticky-edges";
            if (applyTimelineEdit(edit))
                statusBar()->showMessage(tr("Trimming clip edge..."));
            else selectionFile_.reset();
        };
        timeline_->setStickyEdges(stickyEdgesAction_->isChecked());
        connect(stickyEdgesAction_, &QAction::toggled, this, [this](bool sticky) {
            QSettings().setValue("timeline/stickyEdges", sticky);
            timeline_->setStickyEdges(sticky);
        });
        connect(snappingAction_, &QAction::toggled, timeline_, &TimelineView::setSnapping);
        timeline_->editMarker = [this](const QString &id) { showMarker(id); };
        timeline_->moveMarker = [this](const QString &id, int frame) {
            if (const auto *marker = findMarker(id)) updateMarker(*marker, frame, marker->name, marker->tint);
        };
        timeline_->moveRangeEdge = [this](bool inPoint, int frame) {
            if (!rangeButton_->isEnabled()) return;
            setMarkedRange(inPoint ? frame : in_, inPoint ? out_ : frame, true);
        };
        timeline_->trackMenu = [this](const TimelineTrack &track, const QPoint &position, int gap) {
            showTrackMenu(track, position, gap);
        };
        connectJob(load_, [this](bool ok) { finishOpen(ok); });
        connectJob(mcpPreviewJob_, [this](bool ok) { finishMcpPreview(ok); });
        connectJob(mcpAnalysisJob_, [this](bool ok) { finishMcpAnalysis(ok); });
        connectJob(mediaIndexJob_, [this](bool ok) { finishMediaIndex(ok); });
        connectJob(folderScanJob_, [this](bool ok) { finishFolderScan(ok); });
        folderScanTimer_.setSingleShot(true);
        connect(&folderScanTimer_, &QTimer::timeout, this, [this] { startFolderScan(); });
        connect(qApp, &QGuiApplication::applicationStateChanged, this, [this](Qt::ApplicationState state) {
            if (state == Qt::ApplicationActive) scheduleFolderScan();
            else folderScanTimer_.stop();
        });
        mediaIndexTimer_.setSingleShot(true);
        connect(&mediaIndexTimer_, &QTimer::timeout, this, [this] { startMediaIndex(); });
        connectJob(previewJob_, [this](bool ok) { finishPreview(ok); });
        connectJob(exportJob_, [this](bool ok) { finishExport(ok); });
        connectJob(playbackJob_, [this](bool ok) { finishPlaybackPreview(ok); });
        connectJob(scrubMixJob_, [this](bool ok) { finishScrubMix(ok); });
        connectJob(waveformJob_, [this](bool ok) { finishWaveforms(ok); });
        connectPlayback();
        levelTimer_.setInterval(40);
        connect(&levelTimer_, &QTimer::timeout, this, [this] { updateStereoMeter(); });
        configureShortcuts();
        connect(new QShortcut(QKeySequence(Qt::Key_Escape), this), &QShortcut::activated, this,
                [this] { timeline_->clearSelection(); });
        updateActions();
    }

    void openRoom(const QString &filename, bool create = false) {
        if (closing_ || load_.state() != QProcess::NotRunning || filename.isEmpty()) return;
        const auto target = QFileInfo(filename).absoluteFilePath();
        confirmLeave([this, target, create] {
            const auto working = nextWorkingCopy();
            if (working.isEmpty()) return;
            pendingDocument_ = target;
            statusBar()->showMessage((create ? tr("Creating %1...") : tr("Opening %1..."))
                                     .arg(QFileInfo(target).fileName()));
            QStringList arguments{target, "--workspace-copy", working};
            if (create) arguments << "--new";
            loadProject(create ? LoadMode::New : LoadMode::Open, working, 0, arguments);
        });
    }

    void checkStartupPreview(const QString &filename) {
        checkingStartupPreview_ = true;
        openRoom(filename);
    }

    bool startupPreviewVerified() const { return startupPreviewVerified_; }

    void editTimeline(const QString &operation, int destination = -1, const QString &track = {},
                      const QString &anchor = {}) {
        const bool deleting = operation == "--delete" || operation == "--ripple-delete";
        const bool moving = operation == "--move-to";
        if (deleting ? !deleteButton_->isEnabled()
                     : moving ? !moveAction_->isEnabled() : !splitButton_->isEnabled()) return;
        const auto target = nextWorkingCopy();
        if (target.isEmpty()) return;
        statusBar()->showMessage(tr("Applying edit..."));
        QStringList arguments{room_, operation};
        const int editFrame = destination >= 0 ? destination : position_;
        if (!deleting) arguments << QString::number(editFrame);
        if (moving && !track.isEmpty()) arguments << "--move-track" << track;
        arguments << "--save-copy" << target;
        const auto &selection = timeline_->selectedClips();
        if (selection.size() > 1) {
            if (!appendSelectionFile(arguments, selection)) return;
            if (moving) arguments << "--selected-clip" << (anchor.isEmpty() ? selection.front() : anchor);
        } else if (!selection.isEmpty()) {
            arguments << "--selected-clip" << selection.front();
        }
        loadProject(LoadMode::Edit, target, editFrame, arguments);
    }

    void exportTo(const QString &filename, bool rangeOnly = false) {
        if (closing_ || !frames_ || room_.isEmpty() || load_.state() != QProcess::NotRunning
            || exportJob_.state() != QProcess::NotRunning || filename.isEmpty()) return;
        enqueueExport(filename, rangeOnly, {}, false);
    }

protected:
    void closeEvent(QCloseEvent *event) override {
        if (!closing_ && load_.state() != QProcess::NotRunning) {
            closeAfterLoad_ = true;
            event->ignore();
            return;
        }
        if (!closing_ && isDirty()) {
            event->ignore();
            confirmLeave([this] {
                closing_ = true;
                QTimer::singleShot(0, this, [this] { close(); });
            });
            return;
        }
        closing_ = true;
        mcp_.stop();
        resetScrubMix();
        mediaIndexTimer_.stop();
        mediaIndexFile_.reset();
        folderScanTimer_.stop();
        folderScanActive_.reset();
        if (mcpPreviewJob_.state() != QProcess::NotRunning) mcpPreviewJob_.kill();
        if (mcpTranscriptActive_) QFile::remove(mcpTranscriptActive_->fileName());
        else if (mcpAnalysisJob_.state() != QProcess::NotRunning) mcpAnalysisJob_.kill();
        if (waveformJob_.state() != QProcess::NotRunning) waveformJob_.kill();
        if (!busy()) {
            pausePlayback(false);
            QMainWindow::closeEvent(event);
            return;
        }
        pausePlayback(false);
        seekTimer_.stop();
        updateActions();
        statusBar()->showMessage(tr("Closing when the current operation finishes..."));
        event->ignore();
    }

private:

    struct ShortcutBinding {
        QString id;
        QString label;
        QAction *action;
        QList<QKeySequence> defaults;
    };

    void registerShortcut(const QString &id, const QString &label, QAction *action) {
        shortcuts_.push_back({id, label, action, action->shortcuts()});
        const auto configured = QSettings().value("shortcuts/" + id);
        if (configured.isValid())
            action->setShortcut(QKeySequence::fromString(configured.toString(), QKeySequence::PortableText));
    }

    void configureShortcuts() {
        const auto command = [&](const QString &id, const QString &label, const QList<QKeySequence> &keys,
                                 std::function<void()> invoke) {
            auto *action = new QAction(label, this);
            action->setShortcuts(keys);
            addAction(action);
            connect(action, &QAction::triggered, this, std::move(invoke));
            registerShortcut(id, label, action);
        };
        command("new", tr("New project"), QKeySequence::keyBindings(QKeySequence::New), [this] { chooseNewRoom(); });
        command("open", tr("Open project"), QKeySequence::keyBindings(QKeySequence::Open), [this] { chooseRoom(); });
        registerShortcut("save", tr("Save project"), saveAction_);
        registerShortcut("save-as", tr("Save project as"), saveAsAction_);
        command("import", tr("Import media"), {}, [this] { importButton_->click(); });
        registerShortcut("undo", tr("Undo"), undoAction_);
        registerShortcut("redo", tr("Redo"), redoAction_);
        auto cutKeys = cutAction_->shortcuts();
        cutKeys.removeAll(QKeySequence(Qt::SHIFT | Qt::Key_Delete));
        cutAction_->setShortcuts(cutKeys);
        registerShortcut("cut", tr("Cut clip"), cutAction_);
        registerShortcut("copy", tr("Copy clip"), copyAction_);
        registerShortcut("paste", tr("Paste clip"), pasteAction_);
        registerShortcut("select-all-clips", tr("Select all timeline clips"), selectAllClipsAction_);
        command("play", tr("Play or pause"), {QKeySequence(Qt::Key_Space)}, [this] { togglePlayback(); });
        command("previous-frame", tr("Previous frame"), {QKeySequence(Qt::Key_Left)}, [this] { seek(position_ - 1); });
        command("next-frame", tr("Next frame"), {QKeySequence(Qt::Key_Right)}, [this] { seek(position_ + 1); });
        command("split", tr("Split clip"), {}, [this] { splitButton_->click(); });
        command("delete", tr("Delete"), {QKeySequence(Qt::Key_Delete)}, [this] { chooseDelete(); });
        command("ripple-delete", tr("Ripple delete"), {QKeySequence(Qt::SHIFT | Qt::Key_Delete)},
                [this] { chooseDelete(true); });
        registerShortcut("ripple-head", tr("Ripple trim start"), rippleHeadAction_);
        registerShortcut("ripple-tail", tr("Ripple trim end"), rippleTailAction_);
        registerShortcut("sticky-edges", tr("Sticky edges"), stickyEdgesAction_);
        registerShortcut("snapping", tr("Snapping"), snappingAction_);
        registerShortcut("timeline-zoom-in", tr("Zoom in on timeline"), timelineZoomIn_);
        registerShortcut("timeline-zoom-out", tr("Zoom out on timeline"), timelineZoomOut_);
        registerShortcut("timeline-zoom-fit", tr("Fit timeline"), timelineZoomFit_);
        registerShortcut("timeline-skimming", tr("Timeline skimming"), skimmingAction_);
        registerShortcut("audio-scrubbing", tr("Audio scrubbing"), audioScrubAction_);
        registerShortcut("duplicate", tr("Duplicate clip"), duplicateAction_);
        registerShortcut("detach-audio", tr("Detach audio"), detachAudioAction_);
        registerShortcut("freeze-frame", tr("Insert freeze frame"), freezeAction_);
        registerShortcut("reverse", tr("Reverse clip"), reverseAction_);
        registerShortcut("add-title", tr("Insert title"), addTitleAction_);
        registerShortcut("copy-grade", tr("Copy grade"), copyGradeAction_);
        registerShortcut("paste-grade", tr("Paste grade"), pasteGradeAction_);
        registerShortcut("marker", tr("Add marker"), addMarkerAction_);
        command("in", tr("Set in point"), {QKeySequence(Qt::Key_I)}, [this] { markIn(); });
        command("out", tr("Set out point"), {QKeySequence(Qt::Key_O)}, [this] { markOut(); });
        registerShortcut("clear-range", tr("Clear in and out points"), clearRange_);
        registerShortcut("loop", tr("Loop playback"), loopAction_);
        registerShortcut("find-transcripts", tr("Find in transcripts"), findTranscriptAction_);
    }

    void editShortcuts() {
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Keyboard shortcuts"));
        dialog.resize(560, 510);
        auto *layout = new QVBoxLayout(&dialog);
        auto *scroller = new QScrollArea;
        scroller->setWidgetResizable(true);
        auto *content = new QWidget;
        auto *form = new QFormLayout(content);
        scroller->setWidget(content);
        layout->addWidget(scroller);
        std::vector<QKeySequenceEdit *> inputs;
        for (const auto &shortcut : shortcuts_) {
            auto *input = new QKeySequenceEdit(shortcut.action->shortcut());
            input->setObjectName("shortcut-" + shortcut.id);
            input->setAccessibleName(shortcut.label);
            auto *row = new QHBoxLayout;
            row->addWidget(input, 1);
            auto *clear = new QPushButton(tr("Clear"));
            clear->setAccessibleName(tr("Clear %1").arg(shortcut.label));
            connect(clear, &QPushButton::clicked, input, &QKeySequenceEdit::clear);
            row->addWidget(clear);
            form->addRow(shortcut.label, row);
            inputs.push_back(input);
        }
        auto *issue = new QLabel;
        issue->setObjectName("shortcutConflict");
        issue->setWordWrap(true);
        issue->setMinimumHeight(issue->fontMetrics().height() * 2);
        layout->addWidget(issue);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::RestoreDefaults);
        layout->addWidget(buttons);

        const auto keys = [&](size_t index) -> QList<QKeySequence> {
            const auto typed = inputs[index]->keySequence();
            const auto &defaults = shortcuts_[index].defaults;
            if (typed == defaults.value(0)) return defaults;
            return typed.isEmpty() ? QList<QKeySequence>{} : QList<QKeySequence>{typed};
        };
        const auto refresh = [&] {
            QString conflict;
            QList<QPair<QKeySequence, size_t>> used{{QKeySequence(Qt::Key_Escape), shortcuts_.size()}};
            for (size_t index = 0; index < inputs.size() && conflict.isEmpty(); ++index) {
                for (const auto &sequence : keys(index)) {
                    const auto match = std::find_if(used.begin(), used.end(), [&](const auto &item) {
                        return item.second != index
                            && (item.first.matches(sequence) != QKeySequence::NoMatch
                                || sequence.matches(item.first) != QKeySequence::NoMatch);
                    });
                    if (match != used.end()) {
                        conflict = tr("%1 is already used by %2.").arg(sequence.toString(QKeySequence::NativeText),
                            match->second == shortcuts_.size() ? tr("Clear selection") : shortcuts_[match->second].label);
                        break;
                    }
                    used.append({sequence, index});
                }
            }
            issue->setText(conflict);
            buttons->button(QDialogButtonBox::Ok)->setEnabled(conflict.isEmpty());
        };
        for (auto *input : inputs) connect(input, &QKeySequenceEdit::keySequenceChanged, &dialog, refresh);
        connect(buttons->button(QDialogButtonBox::RestoreDefaults), &QPushButton::clicked, &dialog, [&] {
            for (size_t index = 0; index < inputs.size(); ++index)
                inputs[index]->setKeySequence(shortcuts_[index].defaults.value(0));
            refresh();
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        if (dialog.exec() != QDialog::Accepted || !issue->text().isEmpty()) return;

        QSettings settings;
        for (size_t index = 0; index < inputs.size(); ++index) {
            const auto &shortcut = shortcuts_[index];
            const auto chosen = keys(index);
            shortcut.action->setShortcuts(chosen);
            const auto setting = "shortcuts/" + shortcut.id;
            if (chosen == shortcut.defaults) settings.remove(setting);
            else settings.setValue(setting, chosen.value(0).toString(QKeySequence::PortableText));
        }
    }

    void buildUi() {
        auto *file = menuBar()->addMenu(tr("&File"));
        auto *shortcutSettings = file->addAction(tr("Keyboard shortcuts..."), this, [this] { editShortcuts(); });
        shortcutSettings->setObjectName("editKeyboardShortcuts");
        file->addSeparator();
        saveAction_ = file->addAction(tr("&Save"), this, [this] { saveDocument(document_); });
        saveAction_->setShortcuts(QKeySequence::Save);
        saveAction_->setObjectName("saveProject");
        saveAsAction_ = file->addAction(tr("Save &As..."), this, [this] { chooseSaveAs(); });
        saveAsAction_->setShortcuts(QKeySequence::SaveAs);
        saveAsAction_->setObjectName("saveProjectAs");

        auto *edit = menuBar()->addMenu(tr("&Edit"));
        undoAction_ = edit->addAction(tr("&Undo"), this, [this] { restoreRevision(LoadMode::Undo); });
        redoAction_ = edit->addAction(tr("&Redo"), this, [this] { restoreRevision(LoadMode::Redo); });
        undoAction_->setShortcuts(QKeySequence::Undo);
        redoAction_->setShortcuts(QKeySequence::Redo);
        undoAction_->setObjectName("undoEdit");
        redoAction_->setObjectName("redoEdit");
        edit->addSeparator();
        cutAction_ = edit->addAction(tr("Cu&t"), this, [this] {
            copySelection();
            chooseDelete();
        });
        cutAction_->setShortcuts(QKeySequence::Cut);
        cutAction_->setObjectName("cutClip");
        copyAction_ = edit->addAction(tr("&Copy"), this, [this] { copySelection(); });
        copyAction_->setShortcuts(QKeySequence::Copy);
        copyAction_->setObjectName("copyClip");
        pasteAction_ = edit->addAction(tr("&Paste"), this, [this] {
            QStringList edit{"--paste-clips", QString::number(std::max(position_, 0)),
                             clipboard_.room, clipboard_.clips.value(0),
                             clipboard_.document == documentSerial_ ? "same" : "other"};
            if (!appendSelectionFile(edit, clipboard_.clips)) return;
            if (!applyTimelineEdit(edit)) selectionFile_.reset();
        });
        pasteAction_->setShortcuts(QKeySequence::Paste);
        pasteAction_->setObjectName("pasteClip");
        selectAllClipsAction_ = edit->addAction(tr("Select all timeline clips"), this, [this] {
            timeline_->setFocus();
            timeline_->selectAll();
        });
        selectAllClipsAction_->setObjectName("selectAllTimelineClips");
        selectAllClipsAction_->setShortcuts(QKeySequence::SelectAll);
        selectAllClipsAction_->setShortcutContext(Qt::WidgetShortcut);
        edit->addSeparator();
        moveAction_ = edit->addAction(tr("Move clip to playhead"), this, [this] {
            editTimeline("--move-to", position_);
        });
        moveAction_->setObjectName("moveClipToPlayhead");
        duplicateAction_ = edit->addAction(tr("Duplicate clip"), this, [this] {
            applyTimelineEdit({"--duplicate", "--selected-clip", timeline_->selectedClip()});
        });
        duplicateAction_->setShortcut(QKeySequence(Qt::CTRL | Qt::Key_D));
        duplicateAction_->setObjectName("duplicateClip");
        clipGainAction_ = edit->addAction(tr("Set audio clip gain..."), this, [this] { setClipGain(); });
        clipGainAction_->setObjectName("setAudioClipGain");
        voiceIsolationAction_ = edit->addAction(tr("Voice isolation..."), this, [this] { setVoiceIsolation(); });
        voiceIsolationAction_->setObjectName("voiceIsolation");
        detachAudioAction_ = edit->addAction(tr("Detach audio"), this, [this] {
            applyTimelineEdit({"--detach-audio", "--selected-clip", timeline_->selectedClip()});
        });
        detachAudioAction_->setObjectName("detachAudio");
        freezeAction_ = edit->addAction(tr("Insert freeze frame"), this, [this] {
            applyTimelineEdit({"--freeze-frame", QString::number(position_), "2",
                               "--selected-clip", timeline_->selectedClip()});
        });
        freezeAction_->setObjectName("freezeFrame");
        speedAction_ = edit->addAction(tr("Set clip speed..."), this, [this] { setClipSpeed(); });
        speedAction_->setObjectName("setClipSpeed");
        speedRampAction_ = edit->addAction(tr("Set speed ramp..."), this, [this] { setClipSpeedRamp(); });
        speedRampAction_->setObjectName("setClipSpeedRamp");
        reverseAction_ = edit->addAction(tr("Reverse clip"), this, [this] {
            applyTimelineEdit({"--reverse-clip", "--selected-clip", timeline_->selectedClip()});
        });
        reverseAction_->setObjectName("reverseClip");
        framingAction_ = edit->addAction(tr("Set clip framing..."), this, [this] { setClipFraming(); });
        framingAction_->setObjectName("setClipFraming");
        zoomAction_ = edit->addAction(tr("Animate clip zoom..."), this, [this] { setClipMotion(); });
        zoomAction_->setObjectName("setClipZoom");
        xMoveAction_ = edit->addAction(tr("Animate horizontal position..."), this, [this] { setClipMotion("x"); });
        yMoveAction_ = edit->addAction(tr("Animate vertical position..."), this, [this] { setClipMotion("y"); });
        xMoveAction_->setObjectName("setClipXMove");
        yMoveAction_->setObjectName("setClipYMove");
        transitionAction_ = edit->addAction(tr("Set incoming transition..."), this, [this] { setClipTransition(); });
        transitionAction_->setObjectName("setClipTransition");
        gradeAction_ = edit->addAction(tr("Color grade..."), this, [this] { setClipGrade(); });
        copyGradeAction_ = edit->addAction(tr("Copy grade"), this, [this] { copyGrade(); });
        copyGradeAction_->setObjectName("copyGrade");
        pasteGradeAction_ = edit->addAction(tr("Paste grade"), this, [this] { pasteGrade(); });
        pasteGradeAction_->setObjectName("pasteGrade");
        gradeAction_->setObjectName("setClipGrade");
        sourceColorAction_ = edit->addAction(tr("Source color profile..."), this, [this] { setSourceColor(); });
        sourceColorAction_->setObjectName("setSourceColor");
        hueSaturationAction_ = edit->addAction(tr("Hue/Saturation..."), this, [this] { setClipHueSaturation(); });
        hueSaturationAction_->setObjectName("setClipHueSaturation");
        levelsAction_ = edit->addAction(tr("Levels..."), this, [this] { setClipLevels(); });
        levelsAction_->setObjectName("setClipLevels");
        greenScreenAction_ = edit->addAction(tr("Green screen..."), this, [this] { setClipGreenScreen(); });
        greenScreenAction_->setObjectName("setClipGreenScreen");
        maskAction_ = edit->addAction(tr("Mask..."), this, [this] { setClipMask(); });
        maskAction_->setObjectName("setClipMask");
        dropShadowAction_ = edit->addAction(tr("Drop shadow..."), this, [this] { setClipDropShadow(); });
        dropShadowAction_->setObjectName("setClipDropShadow");
        closeGapsAction_ = edit->addAction(tr("Close all gaps"), this, [this] {
            QStringList edit{"--close-all-gaps"};
            const auto selected = timeline_->selectedClip();
            if (!selected.isEmpty()) edit << "--selected-clip" << selected;
            applyTimelineEdit(edit);
        });
        closeGapsAction_->setObjectName("closeAllGaps");
        rippleHeadAction_ = edit->addAction(tr("Ripple trim start to playhead"), this, [this] { rippleTrim(true); });
        rippleTailAction_ = edit->addAction(tr("Ripple trim end to playhead"), this, [this] { rippleTrim(false); });
        rippleHeadAction_->setShortcut(QKeySequence(Qt::Key_Q));
        rippleTailAction_->setShortcut(QKeySequence(Qt::Key_W));
        rippleHeadAction_->setObjectName("rippleTrimHead");
        rippleTailAction_->setObjectName("rippleTrimTail");
        stickyEdgesAction_ = edit->addAction(tr("Sticky edges"));
        stickyEdgesAction_->setObjectName("stickyEdges");
        stickyEdgesAction_->setCheckable(true);
        stickyEdgesAction_->setShortcut(QKeySequence(Qt::Key_R));
        stickyEdgesAction_->setChecked(QSettings().value("timeline/stickyEdges", false).toBool());
        snappingAction_ = edit->addAction(tr("Snapping"));
        snappingAction_->setObjectName("timelineSnapping");
        snappingAction_->setCheckable(true);
        snappingAction_->setChecked(true);
        snappingAction_->setShortcut(QKeySequence(Qt::Key_S));
        addSolidAction_ = edit->addAction(tr("Insert solid color..."), this, [this] { addSolid(); });
        addSolidAction_->setObjectName("insertSolidColor");
        addTitleAction_ = edit->addAction(tr("Insert title..."), this, [this] { editTitle(true); });
        editTitleAction_ = edit->addAction(tr("Edit selected title..."), this, [this] { editTitle(false); });
        addTitleAction_->setObjectName("insertTitle");
        editTitleAction_->setObjectName("editTitle");
        audioFadesAction_ = edit->addAction(tr("Set audio fades..."), this, [this] { setClipFades(false); });
        audioFadesAction_->setObjectName("setAudioFades");
        videoFadesAction_ = edit->addAction(tr("Set video fades..."), this, [this] { setClipFades(true); });
        videoFadesAction_->setObjectName("setVideoFades");

        auto *sequence = menuBar()->addMenu(tr("&Sequence"));
        sequenceAction_ = sequence->addAction(tr("Sequence settings..."), this, [this] { editSequence(); });
        sequenceAction_->setObjectName("sequenceSettings");
        sequenceColorAction_ = sequence->addAction(tr("Sequence color space..."), this, [this] { selectSequenceColor(); });
        sequenceColorAction_->setObjectName("sequenceColorSpace");
        matchSequenceAction_ = sequence->addAction(tr("Match selected video"), this, [this] {
            applyTimelineEdit({"--match-sequence", "--selected-clip", timeline_->selectedClip()});
        });
        matchSequenceAction_->setObjectName("matchSequence");
        alignMusicAction_ = sequence->addAction(tr("Align cuts to music beats..."), this,
                                                [this] { editMusicBeats(true); });
        alignMusicAction_->setObjectName("alignMusicCuts");

        auto *markers = menuBar()->addMenu(tr("&Markers"));
        addMarkerAction_ = markers->addAction(tr("Add or edit marker at playhead"), this, [this] { addMarker(); });
        addMarkerAction_->setShortcut(QKeySequence(Qt::Key_M));
        addMarkerAction_->setObjectName("addTimelineMarker");
        beatMarkersAction_ = markers->addAction(tr("Add music beat markers"), this,
                                               [this] { editMusicBeats(false); });
        beatMarkersAction_->setObjectName("addMusicBeatMarkers");
        markerList_ = markers->addMenu(tr("Go to and edit"));
        markerList_->setObjectName("timelineMarkers");
        clearMarkerAction_ = markers->addAction(tr("Clear all markers"), this, [this] {
            applyTimelineEdit({"--clear-markers"});
        });
        clearMarkerAction_->setObjectName("clearTimelineMarkers");

        auto *magic = menuBar()->addMenu(tr("&Magic"));
        describeEditAction_ = magic->addAction(tr("Describe an edit..."), this, [this] { describeMagicEdit(); });
        describeEditAction_->setObjectName("describeMagicEdit");
        autoCutAction_ = magic->addAction(tr("Build a cut from the library..."), this, [this] { buildLibraryCut(); });
        autoCutAction_->setObjectName("buildLibraryCut");
        magicPlanAction_ = magic->addAction(tr("Open edit plan..."), this, [this] { reviewMagicPlan(); });
        magicPlanAction_->setObjectName("openMagicPlan");
        magic->addSeparator();
        enableMcpAction_ = magic->addAction(tr("Enable local MCP"));
        enableMcpAction_->setObjectName("enableLocalMcp");
        enableMcpAction_->setCheckable(true);
        connect(enableMcpAction_, &QAction::toggled, this, [this](bool enabled) { enableMcp(enabled); });
        copyMcpEndpointAction_ = magic->addAction(tr("Copy MCP endpoint path"), this, [this] {
            QApplication::clipboard()->setText(QDir::toNativeSeparators(mcp_.endpointFile()));
        });
        copyMcpEndpointAction_->setObjectName("copyMcpEndpointPath");
        copyMcpEndpointAction_->setEnabled(false);

        auto *mediaMenu = menuBar()->addMenu(tr("&Media"));
        importLibraryAction_ = mediaMenu->addAction(tr("Import files to library..."), this,
                                                    [this] { chooseImport(true); });
        importLibraryAction_->setObjectName("importToLibrary");
        linkFolderAction_ = mediaMenu->addAction(tr("Link media folder..."), this, [this] { chooseLinkedFolder(); });
        linkFolderAction_->setObjectName("linkMediaFolder");
        refreshFoldersAction_ = mediaMenu->addAction(tr("Refresh linked folders"), this, [this] {
            importLinkedFolders({"--refresh-media-folders"});
        });
        refreshFoldersAction_->setObjectName("refreshMediaFolders");
        placeSourceAction_ = mediaMenu->addAction(tr("Place source range..."), this,
                                                  [this] {
            if (const auto *item = mediaList_->currentItem())
                placeSource(item->data(AssetIdRole).toString(), item->data(AssetKindRole).toString(),
                            item->data(AssetDurationRole).toDouble());
        });
        placeSourceAction_->setObjectName("placeSourceRange");
        findSceneAction_ = mediaMenu->addAction(tr("Find by picture content..."), this,
                                              [this] { findMedia(true); });
        findSceneAction_->setObjectName("findScenes");
        auto *sceneIndex = mediaMenu->addAction(tr("Background scene indexing..."), this,
                                               [this] { configureSceneIndex(); });
        sceneIndex->setObjectName("backgroundSceneIndex");

        auto *captions = menuBar()->addMenu(tr("&Captions"));
        attachTranscriptAction_ = captions->addAction(tr("Import timed transcript..."), this,
                                                      [this] { attachTranscript(); });
        attachTranscriptAction_->setObjectName("attachTranscript");
        transcribeAction_ = captions->addAction(tr("Transcribe selected clip..."), this, [this] { transcribeClip(); });
        transcribeAction_->setObjectName("transcribeClip");
        auto *backgroundTranscription = captions->addAction(tr("Background transcription..."), this,
                                                            [this] { transcribeClip(true); });
        backgroundTranscription->setObjectName("backgroundTranscription");
        findTranscriptAction_ = captions->addAction(tr("Find in transcripts..."), this,
                                                   [this] { findMedia(false); });
        findTranscriptAction_->setObjectName("findInTranscripts");
        findTranscriptAction_->setShortcuts(QKeySequence::Find);
        showCaptionsAction_ = captions->addAction(tr("Show captions"), this, [this](bool visible) {
            applyTimelineEdit({"--captions-visible", visible ? "true" : "false"});
        });
        showCaptionsAction_->setObjectName("showCaptions");
        showCaptionsAction_->setCheckable(true);
        captionStyleAction_ = captions->addAction(tr("Caption style..."), this, [this] { setCaptionStyle(); });
        captionStyleAction_->setObjectName("setCaptionStyle");
        editCaptionAction_ = captions->addAction(tr("Edit caption at playhead..."), this, [this] { editCaptionText(); });
        editCaptionAction_->setObjectName("editCaptionText");

        auto *tracks = menuBar()->addMenu(tr("&Tracks"));
        addVideoTrack_ = tracks->addAction(tr("Add video track"), this, [this] { addTrack("video"); });
        addAudioTrack_ = tracks->addAction(tr("Add audio track"), this, [this] { addTrack("audio"); });
        addVideoTrack_->setObjectName("addVideoTrack");
        addAudioTrack_->setObjectName("addAudioTrack");

        auto *view = menuBar()->addMenu(tr("&View"));
        timelineZoomIn_ = view->addAction(tr("Zoom in on timeline"), this, [this] { timeline_->zoom(1.5); });
        timelineZoomOut_ = view->addAction(tr("Zoom out on timeline"), this, [this] { timeline_->zoom(1 / 1.5); });
        timelineZoomFit_ = view->addAction(tr("Fit timeline"), this, [this] { timeline_->zoomToFit(); });
        timelineZoomIn_->setObjectName("timelineZoomIn");
        timelineZoomOut_->setObjectName("timelineZoomOut");
        timelineZoomFit_->setObjectName("timelineZoomFit");
        timelineZoomIn_->setIconText(tr("+"));
        timelineZoomOut_->setIconText(tr("−"));
        timelineZoomFit_->setIconText(tr("Fit"));
        timelineZoomIn_->setShortcuts({QKeySequence(Qt::CTRL | Qt::Key_Equal), QKeySequence(Qt::Key_Equal)});
        timelineZoomOut_->setShortcuts({QKeySequence(Qt::CTRL | Qt::Key_Minus), QKeySequence(Qt::Key_Minus)});
        timelineZoomFit_->setShortcuts({QKeySequence(Qt::SHIFT | Qt::Key_Z), QKeySequence(Qt::CTRL | Qt::Key_0)});
        view->addSeparator();
        skimmingAction_ = view->addAction(tr("Timeline skimming"));
        skimmingAction_->setObjectName("timelineSkimming");
        skimmingAction_->setCheckable(true);
        skimmingAction_->setChecked(QSettings().value("timeline/skimming", true).toBool());
        skimmingAction_->setShortcut(QKeySequence(Qt::Key_K));
        connect(skimmingAction_, &QAction::toggled, this, [this](bool enabled) {
            QSettings().setValue("timeline/skimming", enabled);
            if (!enabled) setSkimFrame(std::nullopt);
        });
        audioScrubAction_ = view->addAction(tr("Audio scrubbing"));
        audioScrubAction_->setObjectName("audioScrubbing");
        audioScrubAction_->setCheckable(true);
        audioScrubAction_->setChecked(QSettings().value("timeline/audioScrubbing", false).toBool());
        audioScrubAction_->setShortcut(QKeySequence(Qt::SHIFT | Qt::Key_S));
        connect(audioScrubAction_, &QAction::toggled, this, [this](bool enabled) {
            QSettings().setValue("timeline/audioScrubbing", enabled);
            if (enabled) startScrubMix(skimFrame_.value_or(position_));
            else resetScrubMix();
        });
        playFromSkimAction_ = view->addAction(tr("Play from skimmer"));
        playFromSkimAction_->setObjectName("playFromSkimmer");
        playFromSkimAction_->setCheckable(true);
        playFromSkimAction_->setChecked(QSettings().value("timeline/playFromSkimmer", true).toBool());
        connect(playFromSkimAction_, &QAction::toggled, this, [](bool enabled) {
            QSettings().setValue("timeline/playFromSkimmer", enabled);
        });

        auto *central = new QWidget;
        auto *layout = new QVBoxLayout(central);
        layout->setContentsMargins(14, 12, 14, 8);
        layout->setSpacing(11);
        setCentralWidget(central);

        auto *bar = new QHBoxLayout;
        projectName_ = new QLabel(tr("Untitled"));
        projectName_->setObjectName("projectName");
        projectName_->setTextFormat(Qt::PlainText);
        projectName_->setSizePolicy(QSizePolicy::Ignored, QSizePolicy::Preferred);
        newButton_ = new QPushButton(tr("New..."));
        newButton_->setObjectName("newProject");
        openButton_ = new QPushButton(tr("Open project..."));
        openButton_->setObjectName("openProject");
        splitButton_ = new QPushButton(tr("Split"));
        splitButton_->setObjectName("splitProject");
        splitButton_->setToolTip(tr("Split the selected clips, or all unlocked clips, at the playhead"));
        trimButton_ = new QPushButton(tr("Trim"));
        trimButton_->setObjectName("trimProject");
        auto *trimOptions = new QMenu(trimButton_);
        trimOptions->addAction(tr("Trim start to playhead"), this, [this] {
            editTimeline("--trim-head");
        });
        trimOptions->addAction(tr("Trim end to playhead"), this, [this] {
            editTimeline("--trim-tail");
        });
        trimButton_->setMenu(trimOptions);
        deleteButton_ = new QPushButton(tr("Delete"));
        deleteButton_->setObjectName("deleteProject");
        deleteButton_->setToolTip(tr("Delete the selected clips and their unlocked links"));
        auto *deletions = new QMenu(deleteButton_);
        deletions->addAction(tr("Delete"), this, [this] { chooseDelete(); });
        deletions->addAction(tr("Ripple delete"), this, [this] { chooseDelete(true); });
        deleteButton_->setMenu(deletions);
        exportButton_ = new QPushButton(tr("Export"));
        exportButton_->setObjectName("exportProject");
        auto *formats = new QMenu(exportButton_);
        formats->addAction(tr("MP4 video..."), this, [this] { chooseExport(".mp4", tr("MP4 video (*.mp4)")); });
        formats->addAction(tr("WAV audio..."), this, [this] { chooseExport(".wav", tr("WAV audio (*.wav)")); });
        auto *fcpxml = formats->addAction(tr("Final Cut Pro XML..."), this, [this] {
            chooseExport(".fcpxml", tr("Final Cut Pro XML (*.fcpxml)"));
        });
        fcpxml->setObjectName("exportFcpXml");
        formats->addSeparator();
        rangeVideo_ = formats->addAction(tr("Marked range as MP4..."), this, [this] {
            chooseExport(".mp4", tr("MP4 video (*.mp4)"), true);
        });
        rangeAudio_ = formats->addAction(tr("Marked range as WAV..."), this, [this] {
            chooseExport(".wav", tr("WAV audio (*.wav)"), true);
        });
        formats->addSeparator();
        auto *framing = formats->addAction(tr("MP4 framing..."), this, [this] { chooseVideoFraming(); });
        framing->setObjectName("configureExportFraming");
        auto *loudness = formats->addMenu(tr("Loudness target"));
        loudnessTargets_ = new QActionGroup(loudness);
        loudnessTargets_->setExclusive(true);
        const auto addTarget = [&](const QString &label, const QString &name, const QVariant &target = {}) {
            auto *option = loudness->addAction(label);
            option->setObjectName(name);
            option->setCheckable(true);
            option->setData(target);
            loudnessTargets_->addAction(option);
            return option;
        };
        addTarget(tr("As mixed"), "loudnessAsMixed")->setChecked(true);
        addTarget(tr("-14 LUFS (web and YouTube)"), "loudnessWeb", -14);
        addTarget(tr("-16 LUFS (podcasts)"), "loudnessPodcast", -16);
        addTarget(tr("-23 LUFS (broadcast)"), "loudnessBroadcast", -23);
        formats->addSeparator();
        auto *meter = formats->addAction(tr("Measure mix loudness..."), this, [this] { measureMixLoudness(false); });
        meter->setObjectName("measureMixLoudness");
        rangeLoudness_ = formats->addAction(tr("Measure marked range loudness..."), this, [this] {
            measureMixLoudness(true);
        });
        rangeLoudness_->setObjectName("measureRangeLoudness");
        exportButton_->setMenu(formats);
        bar->addWidget(newButton_);
        bar->addWidget(openButton_);
        bar->addWidget(projectName_, 1);
        bar->addWidget(splitButton_);
        bar->addWidget(trimButton_);
        bar->addWidget(deleteButton_);
        bar->addWidget(exportButton_);
        layout->addLayout(bar);
        connect(newButton_, &QPushButton::clicked, this, [this] { chooseNewRoom(); });
        connect(openButton_, &QPushButton::clicked, this, [this] { chooseRoom(); });
        connect(splitButton_, &QPushButton::clicked, this, [this] {
            editTimeline("--split-frame");
        });

        auto *workspace = new QSplitter(Qt::Vertical);
        workspace->setChildrenCollapsible(false);
        auto *panels = new QSplitter(Qt::Horizontal);
        panels->setChildrenCollapsible(false);
        auto *media = new QWidget;
        auto *mediaLayout = new QVBoxLayout(media);
        mediaLayout->setContentsMargins(0, 0, 0, 0);
        auto *mediaTitle = new QLabel(tr("Media"));
        mediaTitle->setProperty("section", true);
        mediaList_ = new QListWidget;
        mediaList_->setObjectName("mediaList");
        mediaList_->setAccessibleName(tr("Timeline media"));
        mediaList_->setMinimumWidth(125);
        auto *mediaBar = new QHBoxLayout;
        importButton_ = new QPushButton(tr("Import..."));
        importButton_->setObjectName("importMedia");
        importButton_->setToolTip(tr("Append media to the timeline"));
        mediaBar->addWidget(mediaTitle, 1);
        mediaBar->addWidget(importButton_);
        mediaLayout->addLayout(mediaBar);
        connect(importButton_, &QPushButton::clicked, this, [this] { chooseImport(); });
        mediaLayout->addWidget(mediaList_, 1);
        connect(mediaList_, &QListWidget::itemActivated, this, [this](QListWidgetItem *item) {
            if (item->data(AssetOfflineRole).toBool()) {
                chooseRelink(item);
            } else {
                const int frame = item->data(FirstFrameRole).toInt();
                if (frame >= 0) seek(frame);
            }
        });
        connect(mediaList_, &QListWidget::currentItemChanged, this, [this](QListWidgetItem *item) {
            placeSourceAction_->setEnabled(openButton_->isEnabled() && item);
        });
        mediaList_->setContextMenuPolicy(Qt::CustomContextMenu);
        connect(mediaList_, &QListWidget::customContextMenuRequested, this, [this](const QPoint &point) {
            auto *item = mediaList_->itemAt(point);
            if (!item || !openButton_->isEnabled()) return;
            const auto id = item->data(AssetIdRole).toString();
            const auto path = item->data(AssetPathRole).toString();
            const auto kind = item->data(AssetKindRole).toString();
            const auto duration = item->data(AssetDurationRole).toDouble();
            QMenu menu(this);
            auto *place = menu.addAction(tr("Place source range..."));
            auto *relink = menu.addAction(tr("Relink media..."));
            const auto *selected = menu.exec(mediaList_->viewport()->mapToGlobal(point));
            if (selected == place) placeSource(id, kind, duration);
            else if (selected == relink) chooseRelink(id, path);
        });
        panels->addWidget(media);

        auto *viewer = new QWidget;
        auto *viewerLayout = new QVBoxLayout(viewer);
        viewerLayout->setContentsMargins(0, 0, 0, 0);
        auto *viewerBar = new QHBoxLayout;
        auto *viewerTitle = new QLabel(tr("Preview"));
        viewerTitle->setProperty("section", true);
        positionLabel_ = new QLabel;
        positionLabel_->setObjectName("positionLabel");
        viewerBar->addWidget(viewerTitle);
        viewerBar->addStretch();
        previewState_ = new QLabel;
        previewState_->setProperty("section", true);
        viewerBar->addWidget(previewState_);
        viewerBar->addWidget(positionLabel_);
        stereoMeter_ = new StereoMeter;
        viewerBar->addWidget(stereoMeter_);
        playButton_ = new QPushButton(tr("Play"));
        playButton_->setObjectName("playTimeline");
        playButton_->setToolTip(tr("Play or pause the timeline (Space)"));
        viewerBar->addWidget(playButton_);
        connect(playButton_, &QPushButton::clicked, this, [this] { togglePlayback(); });
        viewerLayout->addLayout(viewerBar);
        preview_ = new Preview;
        preview_->showFrame({}, tr("Open a .room project to preview its timeline"));
        previewStack_ = new QStackedWidget;
        auto *video = new QVideoWidget;
        video->setAspectRatioMode(Qt::KeepAspectRatio);
        previewStack_->addWidget(preview_);
        previewStack_->addWidget(video);
        player_.setVideoOutput(video);
        viewerLayout->addWidget(previewStack_, 1);
        panels->addWidget(viewer);
        panels->setStretchFactor(1, 1);
        panels->setSizes({220, 810});

        auto *timelinePanel = new QWidget;
        timelinePanel->setMinimumHeight(230);
        auto *timelineLayout = new QVBoxLayout(timelinePanel);
        timelineLayout->setContentsMargins(0, 0, 0, 0);
        auto *timelineTitle = new QLabel(tr("Timeline"));
        timelineTitle->setProperty("section", true);
        auto *rangeBar = new QHBoxLayout;
        rangeBar->addWidget(timelineTitle, 1);
        rangeLabel_ = new QLabel;
        rangeLabel_->setObjectName("markedRange");
        rangeBar->addWidget(rangeLabel_);
        rangeButton_ = new QPushButton(tr("Range"));
        rangeButton_->setObjectName("rangeMenu");
        auto *rangeMenu = new QMenu(rangeButton_);
        rangeMenu->addAction(tr("Set in point (I)"), this, [this] { markIn(); });
        rangeMenu->addAction(tr("Set out point (O)"), this, [this] { markOut(); });
        clearRange_ = rangeMenu->addAction(tr("Clear range"), this, [this] { setMarkedRange(-1, -1); });
        rangeMenu->addSeparator();
        loopAction_ = rangeMenu->addAction(tr("Loop playback"));
        loopAction_->setObjectName("loopPlayback");
        loopAction_->setCheckable(true);
        loopAction_->setChecked(QSettings().value("playback/loop", false).toBool());
        connect(loopAction_, &QAction::toggled, this, [this](bool looping) {
            QSettings().setValue("playback/loop", looping);
            refreshPlaybackSpan();
        });
        rangeButton_->setMenu(rangeMenu);
        rangeBar->addWidget(rangeButton_);
        timelineLayout->addLayout(rangeBar);
        auto *scroll = new QScrollArea;
        scroll->setWidgetResizable(true);
        timeline_ = new TimelineView;
        timeline_->addAction(selectAllClipsAction_);
        scroll->setWidget(timeline_);
        timelineLayout->addWidget(scroll, 1);
        auto *timelineNavigation = new QHBoxLayout;
        auto *timelineScroll = new QScrollBar(Qt::Horizontal);
        timelineScroll->setObjectName("timelineScroll");
        timelineScroll->setAccessibleName(tr("Scroll timeline"));
        connect(timelineScroll, &QScrollBar::valueChanged, timeline_, &TimelineView::setFirstVisibleFrame);
        timelineNavigation->addWidget(timelineScroll, 1);
        for (auto *action : {timelineZoomOut_, timelineZoomIn_, timelineZoomFit_}) {
            auto *button = new QToolButton;
            button->setDefaultAction(action);
            button->setAccessibleName(action->text());
            timelineNavigation->addWidget(button);
        }
        timeline_->viewChanged = [this, timelineScroll](int first, int visible, int total) {
            const QSignalBlocker block(timelineScroll);
            timelineScroll->setRange(0, total - visible);
            timelineScroll->setPageStep(visible);
            timelineScroll->setValue(first);
            timelineScroll->setEnabled(visible < total);
            timelineZoomIn_->setEnabled(total > 0);
            timelineZoomOut_->setEnabled(visible < total);
            timelineZoomFit_->setEnabled(visible < total);
        };
        timeline_->zoomToFit();
        timelineLayout->addLayout(timelineNavigation);
        workspace->addWidget(panels);
        workspace->addWidget(timelinePanel);
        workspace->setStretchFactor(0, 2);
        workspace->setStretchFactor(1, 1);
        workspace->setSizes({435, 216});
        layout->addWidget(workspace, 1);
        statusBar()->setSizeGripEnabled(false);
    }

    void chooseNewRoom() {
        if (!newButton_->isEnabled()) return;
        const auto folder = document_.isEmpty() ? QDir::home() : QFileInfo(document_).dir();
        auto filename = QFileDialog::getSaveFileName(this, tr("New Editroom project"),
                                                     folder.filePath("Untitled.room"),
                                                     tr("Editroom projects (*.room)"), nullptr,
                                                     QFileDialog::DontConfirmOverwrite);
        if (!filename.isEmpty() && !filename.endsWith(".room", Qt::CaseInsensitive)) filename += ".room";
        openRoom(filename, true);
    }

    void chooseRoom() {
        if (!openButton_->isEnabled()) return;
        openRoom(QFileDialog::getOpenFileName(this, tr("Open Editroom project"), document_,
                                             tr("Editroom projects (*.room *.cutplay)")));
    }

    void chooseDelete(bool ripple = false) {
        editTimeline(ripple ? "--ripple-delete" : "--delete");
    }

    QString chooseRoomCopy(const QString &suffix, const QString &title) {
        const QFileInfo project(document_);
        const auto suggested = project.dir().filePath(project.completeBaseName() + suffix);
        auto filename = QFileDialog::getSaveFileName(this, title, suggested,
                                                     tr("Editroom projects (*.room)"), nullptr,
                                                     QFileDialog::DontConfirmOverwrite);
        if (!filename.isEmpty() && !filename.endsWith(".room", Qt::CaseInsensitive)) filename += ".room";
        return filename;
    }

    void chooseSaveAs() {
        if (!saveAsAction_->isEnabled()) return;
        const auto filename = chooseRoomCopy("-copy.room", tr("Save Editroom project as"));
        if (!filename.isEmpty()) saveDocument(QFileInfo(filename).absoluteFilePath(), true);
    }

    void saveDocument(const QString &filename, bool saveAs = false, std::function<void()> next = {}) {
        if (filename.isEmpty() || load_.state() != QProcess::NotRunning) return;
        pendingDocument_ = filename;
        afterSave_ = std::move(next);
        statusBar()->showMessage(tr("Saving %1...").arg(QFileInfo(filename).fileName()));
        QStringList arguments{room_, "--in-frame", QString::number(in_), "--out-frame", QString::number(out_)};
        if (saveAs) {
            arguments << "--copy-project" << filename << "--report-document-hash";
        } else {
            arguments << "--replace-project" << filename << "--expected-hash" << documentHash_;
        }
        loadProject(saveAs ? LoadMode::SaveAs : LoadMode::Save, room_, position_, arguments);
    }

    QString nextWorkingCopy() {
        if (workspace_.isValid()) return workspace_.filePath(QString("revision-%1.room").arg(++revisionNumber_));
        const auto error = tr("Could not create a folder for the working project.");
        if (!finishStartupPreviewCheck(error)) QMessageBox::warning(this, tr("Editroom"), error);
        return {};
    }

    bool isDirty() const {
        return !document_.isEmpty()
            && (room_ != saved_.filename || in_ != saved_.inPoint || out_ != saved_.outPoint);
    }

    void confirmLeave(std::function<void()> next) {
        if (!isDirty()) {
            next();
            return;
        }
        const auto answer = QMessageBox::warning(this, tr("Unsaved changes"),
            tr("Save changes to %1?").arg(QFileInfo(document_).fileName()),
            QMessageBox::Save | QMessageBox::Discard | QMessageBox::Cancel, QMessageBox::Save);
        if (answer == QMessageBox::Save) saveDocument(document_, false, std::move(next));
        else if (answer == QMessageBox::Discard) next();
    }

    void chooseImport(bool libraryOnly = false) {
        if (!importButton_->isEnabled()) return;
        const auto title = libraryOnly ? tr("Import files to library") : tr("Import video, audio or images");
        const auto files = QFileDialog::getOpenFileNames(this, title,
                                                        QFileInfo(document_).absolutePath(),
                                                        tr("All files (*)"));
        if (files.isEmpty()) return;
        pendingImport_ = files;
        libraryImport_ = libraryOnly;
        folderImport_ = false;
        if (!startImport(false)) pendingImport_.clear();
    }

    bool startImport(bool matchFirstVideo) {
        const auto target = nextWorkingCopy();
        if (target.isEmpty()) return false;
        statusBar()->showMessage(tr("Importing media..."));
        QStringList arguments{room_, "--save-copy", target, "--ffprobe", ffprobe_};
        if (matchFirstVideo) arguments << "--match-first-video";
        for (const auto &file : pendingImport_) arguments << (libraryImport_ ? "--import-media" : "--append-media") << file;
        loadProject(LoadMode::Import, target, libraryImport_ ? position_ : frames_, arguments);
        return true;
    }

    void chooseLinkedFolder() {
        if (!importButton_->isEnabled()) return;
        const auto folder = QFileDialog::getExistingDirectory(this, tr("Link media folder"),
                                                               QFileInfo(document_).absolutePath());
        if (!folder.isEmpty()) importLinkedFolders({"--link-media-folder", folder});
    }

    void importLinkedFolders(const QStringList &options) {
        if (!importButton_->isEnabled()) return;
        const auto target = nextWorkingCopy();
        if (target.isEmpty()) return;
        pendingImport_.clear();
        folderImport_ = true;
        statusBar()->showMessage(tr("Scanning linked media folders..."));
        QStringList arguments{room_, "--save-copy", target, "--ffprobe", ffprobe_};
        arguments << options;
        loadProject(LoadMode::Import, target, position_, arguments);
    }

    void scheduleFolderScan() {
        if (!closing_ && !room_.isEmpty() && folderCount_ > 0) folderScanTimer_.start(600);
    }

    void startFolderScan() {
        if (closing_ || room_.isEmpty() || !folderCount_ || folderScanJob_.state() != QProcess::NotRunning) return;
        if (!openButton_->isEnabled() || playbackWanted_ || QApplication::activeModalWidget()) {
            scheduleFolderScan();
            return;
        }
        if (!workspace_.isValid()) return;
        folderScanActive_ = std::make_unique<QTemporaryFile>(workspace_.filePath("folders-XXXXXX.active"));
        if (!folderScanActive_->open()) {
            folderScanActive_.reset();
            return;
        }
        folderScanActive_->close();
        folderScanRoom_ = room_;
        folderScanTarget_ = nextWorkingCopy();
        run(folderScanJob_, {folderScanRoom_, "--refresh-media-folders", "--ffprobe", ffprobe_,
                            "--folder-scan-active", folderScanActive_->fileName(), "--save-copy", folderScanTarget_});
    }

    bool folderMediaChanged(const ProjectView &project) const {
        if (static_cast<int>(project.media.size()) != mediaList_->count()) return true;
        for (int index = 0; index < mediaList_->count(); ++index) {
            const auto &entry = project.media[index];
            const auto *item = mediaList_->item(index);
            if (item->data(AssetIdRole).toString() != entry.id
                || item->data(AssetPathRole).toString() != entry.path
                || item->data(AssetSourceStampRole).toString() != entry.sourceStamp
                || item->data(AssetOfflineRole).toBool() != entry.offline) return true;
        }
        return false;
    }

    void finishFolderScan(bool ok) {
        folderScanActive_.reset();
        const auto source = std::exchange(folderScanRoom_, {});
        const auto target = std::exchange(folderScanTarget_, {});
        if (closing_) {
            QFile::remove(target);
            operationFinished();
            return;
        }
        if (source != room_ || !openButton_->isEnabled() || playbackWanted_ || QApplication::activeModalWidget()) {
            QFile::remove(target);
            scheduleFolderScan();
            return;
        }
        const auto project = ok ? decodeTimeline(folderScanJob_.readAllStandardOutput()) : ProjectView{};
        if (project.fps <= 0) {
            QFile::remove(target);
            if (!ok) statusBar()->showMessage(tr("Linked folder scan failed. %1").arg(backendError(folderScanJob_)), 5000);
            return;
        }
        if (project.unchangedImport) {
            QFile::remove(target);
            if (folderMediaChanged(project)) loadProject(LoadMode::RefreshMedia, room_, position_, {room_});
            return;
        }
        folderImport_ = true;
        pendingImport_.clear();
        loadProject(LoadMode::Import, target, position_, {target});
    }

    bool offerSequenceMatch(const QJsonObject &suggestion) {
        QMessageBox prompt(QMessageBox::Question, tr("Match sequence to imported video"),
            tr("Match the sequence to “%1”?").arg(suggestion.value("name").toString()), QMessageBox::NoButton, this);
        prompt.setTextFormat(Qt::PlainText);
        const auto rate = framesPerSecond(suggestion.value("fps").toString());
        prompt.setInformativeText(tr("%1 × %2 at %3 fps\nCurrent sequence is %4 × %5 at %6 fps.")
                                  .arg(suggestion.value("width").toInt()).arg(suggestion.value("height").toInt())
                                  .arg(rate, 0, 'g', 6).arg(frameSize_.width()).arg(frameSize_.height())
                                  .arg(fps_, 0, 'g', 6));
        auto *match = prompt.addButton(tr("Match"), QMessageBox::AcceptRole);
        auto *keep = prompt.addButton(tr("Keep current"), QMessageBox::RejectRole);
        prompt.setDefaultButton(match);
        prompt.setEscapeButton(keep);
        prompt.exec();
        return prompt.clickedButton() == match;
    }

    void chooseRelink(QListWidgetItem *item) {
        chooseRelink(item->data(AssetIdRole).toString(), item->data(AssetPathRole).toString());
    }

    void chooseRelink(const QString &assetId, const QString &oldPath) {
        if (!openButton_->isEnabled() || assetId.isEmpty()) return;
        const auto folder = QFileInfo(oldPath).absoluteDir();
        const auto filename = QFileDialog::getOpenFileName(this, tr("Locate media"),
            folder.exists() ? folder.absolutePath() : QFileInfo(document_).absolutePath());
        if (filename.isEmpty()) return;
        const auto target = nextWorkingCopy();
        if (target.isEmpty()) return;
        statusBar()->showMessage(tr("Relinking media..."));
        const QStringList arguments{room_, "--relink-media", assetId, filename,
                                    "--ffprobe", ffprobe_, "--save-copy", target};
        loadProject(LoadMode::Relink, target, position_, arguments);
    }

    void placeSource(const QString &id, const QString &kind, double sourceDuration) {
        if (id.isEmpty() || !openButton_->isEnabled() || fps_ <= 0) return;
        const bool still = kind == "image";
        const bool sound = kind == "audio";
        const auto step = 1 / fps_;
        const auto seconds = std::floor(sourceDuration * fps_ + 0.000001) / fps_;
        const auto maximumTime = std::numeric_limits<int>::max() / fps_;
        if (!still && seconds < step) {
            QMessageBox::warning(this, tr("Place source range"), tr("The source is shorter than one timeline frame."));
            return;
        }
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Place source range"));
        auto *form = new QFormLayout(&dialog);
        auto time = [&](const QString &name, double minimum, double maximum, double value) {
            auto *field = new QDoubleSpinBox;
            field->setObjectName(name);
            field->setDecimals(6);
            field->setSingleStep(step);
            field->setRange(minimum, maximum);
            field->setValue(value);
            field->setSuffix(tr(" s"));
            return field;
        };
        auto *onTimeline = time("sourcePlacementTimeline", 0, maximumTime, std::max(0, position_) / fps_);
        form->addRow(tr("Timeline start"), onTimeline);
        QDoubleSpinBox *source = nullptr;
        if (!still) {
            source = time("sourcePlacementIn", 0, std::max(0.0, seconds - step), 0);
            form->addRow(tr("Source in point"), source);
        }
        auto *length = time("sourcePlacementDuration", step, still ? maximumTime : seconds, still ? 5 : seconds);
        form->addRow(tr("Duration"), length);
        if (source) {
            connect(source, qOverload<double>(&QDoubleSpinBox::valueChanged), &dialog,
                    [=](double in) { length->setMaximum(std::max(step, seconds - in)); });
        }
        auto *track = new QComboBox;
        track->setObjectName("sourcePlacementTrack");
        track->addItem(tr("Automatic"), QString{});
        for (const auto &candidate : timeline_->tracks()) {
            if (!candidate.locked && candidate.video != sound)
                track->addItem(QString(sound ? "A%1" : "V%1").arg(candidate.number), candidate.id);
        }
        form->addRow(tr("Destination track"), track);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        form->addRow(buttons);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;
        QJsonObject options{{"asset_id", id}, {"start", onTimeline->value()},
                            {"duration", length->value()}};
        if (source) options.insert("source_start", source->value());
        if (track->currentIndex() > 0) options.insert("track", track->currentData().toString());
        const auto json = QString::fromUtf8(QJsonDocument(options).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--place-source", json});
    }

    const TimelineClip *selectedSourceClip() const {
        if (const auto *video = timeline_->selectedClipOfKind(true))
            return video->kind == "video" && !video->frozen ? video : nullptr;
        return timeline_->selectedClipOfKind(false);
    }

    void attachTranscript() {
        if (!attachTranscriptAction_->isEnabled()) return;
        const auto id = timeline_->selectedClip();
        const auto filename = QFileDialog::getOpenFileName(this, tr("Import timed transcript"), {},
                                                            tr("Timed transcript (*.json)"));
        if (!filename.isEmpty())
            applyTimelineEdit({"--attach-transcript", filename, "--selected-clip", id});
    }

    QStringList transcriptCacheArguments() const {
        QSettings settings;
        const auto model = settings.value("transcription/model").toString();
        const auto cache = QStandardPaths::writableLocation(QStandardPaths::CacheLocation);
        if (model.isEmpty() || cache.isEmpty()) return {};
        return {"--transcript-cache", QDir(cache).filePath("transcripts"), "--transcript-cache-model", model,
                "--transcript-language", settings.value("transcription/language", QStringLiteral("auto")).toString()};
    }

    void requestMediaIndex() {
        if (closing_ || room_.isEmpty() || mediaIndexSources_.isEmpty()) return;
        QSettings settings;
        transcriptIndexRequested_ = settings.value("transcription/automatic", false).toBool();
        sceneIndexRequested_ = settings.value("sceneSearch/automatic", false).toBool();
        if (transcriptIndexRequested_ || sceneIndexRequested_) mediaIndexTimer_.start(800);
    }

    void startMediaIndex() {
        if ((!transcriptIndexRequested_ && !sceneIndexRequested_) || closing_
            || mediaIndexJob_.state() != QProcess::NotRunning) return;
        if (!openButton_->isEnabled() || playbackWanted_ || QApplication::activeModalWidget()) {
            mediaIndexTimer_.start(800);
            return;
        }
        QSettings settings;
        QString interpreter;
        QStringList arguments{room_, "--ffmpeg", ffmpeg_};
        if (std::exchange(transcriptIndexRequested_, false)) {
            mediaIndexKind_ = MediaIndexKind::Speech;
            const auto cache = transcriptCacheArguments();
            if (cache.isEmpty()) {
                if (sceneIndexRequested_) mediaIndexTimer_.start(0);
                return;
            }
            arguments << "--index-transcripts" << "--whisper-cli"
                      << settings.value("transcription/executable", QStringLiteral("whisper-cli")).toString()
                      << cache;
        } else {
            sceneIndexRequested_ = false;
            mediaIndexKind_ = MediaIndexKind::Scenes;
            const auto folder = settings.value("sceneSearch/model").toString();
            if (folder.isEmpty()) return;
            interpreter = settings.value("sceneSearch/python", python_).toString();
            arguments << "--index-scenes" << "--scene-model" << folder;
        }
        mediaIndexFile_ = std::make_unique<QTemporaryFile>(workspace_.filePath("index-XXXXXX.active"));
        if (!mediaIndexFile_->open()) {
            mediaIndexFile_.reset();
            statusBar()->showMessage(tr("Could not start background media indexing."), 5000);
            if (sceneIndexRequested_) mediaIndexTimer_.start(0);
            return;
        }
        mediaIndexFile_->close();
        arguments << (mediaIndexKind_ == MediaIndexKind::Speech ? "--transcript-index-active" : "--scene-index-active")
                  << mediaIndexFile_->fileName();
        mediaIndexDocument_ = documentSerial_;
        run(mediaIndexJob_, arguments, interpreter);
    }

    void finishMediaIndex(bool ok) {
        const auto result = QJsonDocument::fromJson(mediaIndexJob_.readAllStandardOutput()).object();
        const bool showResult = mediaIndexFile_ && !closing_ && mediaIndexDocument_ == documentSerial_;
        mediaIndexFile_.reset();
        if (showResult) {
            const auto failed = result.value("failed").toInt();
            const auto created = result.value("created").toInt();
            if (!ok) statusBar()->showMessage(backendError(mediaIndexJob_), 7000);
            else if (failed) statusBar()->showMessage(result.value("error").toString(), 7000);
            else if (created) {
                const auto message = mediaIndexKind_ == MediaIndexKind::Speech
                    ? tr("Indexed %n source transcript(s).", nullptr, created)
                    : tr("Indexed %n picture source(s).", nullptr, created);
                statusBar()->showMessage(message, 4000);
            }
        }
        if (!closing_ && (transcriptIndexRequested_ || sceneIndexRequested_)) mediaIndexTimer_.start(800);
        if (closing_) operationFinished();
    }

    void transcribeClip(bool configureBackground = false) {
        if (!configureBackground && !transcribeAction_->isEnabled()) return;
        const auto id = timeline_->selectedClip();
        QSettings preferences;
        QDialog dialog(this);
        dialog.setWindowTitle(configureBackground ? tr("Background transcription") : tr("Transcribe selected clip"));
        auto *form = new QFormLayout(&dialog);
        auto *executable = new QLineEdit(preferences.value("transcription/executable",
                                                           QStringLiteral("whisper-cli")).toString());
        executable->setObjectName("transcriptionExecutable");
        auto *model = new QLineEdit(preferences.value("transcription/model").toString());
        model->setObjectName("transcriptionModel");
        auto *language = new QLineEdit(preferences.value("transcription/language", QStringLiteral("auto")).toString());
        language->setObjectName("transcriptionLanguage");
        language->setValidator(new QRegularExpressionValidator(QRegularExpression("auto|[a-z]{2,3}"), language));
        auto fileRow = [&](const QString &label, QLineEdit *field, const QString &filter) {
            auto *row = new QHBoxLayout;
            row->addWidget(field, 1);
            auto *button = new QPushButton(tr("Browse..."));
            connect(button, &QPushButton::clicked, &dialog, [&, field, filter, label] {
                const auto chosen = QFileDialog::getOpenFileName(&dialog, label, field->text(), filter);
                if (!chosen.isEmpty()) field->setText(chosen);
            });
            row->addWidget(button);
            form->addRow(label, row);
        };
        fileRow(tr("Whisper command"), executable, tr("All files (*)"));
        fileRow(tr("Whisper model"), model, tr("Whisper models (*.bin);;All files (*)"));
        form->addRow(tr("Language (auto, en, zh)"), language);
        QCheckBox *automatic = nullptr;
        if (configureBackground) {
            automatic = new QCheckBox(tr("Index source audio when Editroom is idle"));
            automatic->setObjectName("automaticTranscription");
            automatic->setChecked(preferences.value("transcription/automatic", false).toBool());
            form->insertRow(0, automatic);
        }
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        form->addRow(buttons);
        const auto refresh = [&] {
            const bool needsModel = !automatic || automatic->isChecked();
            buttons->button(QDialogButtonBox::Ok)->setEnabled(!needsModel || (!executable->text().trimmed().isEmpty()
                && !model->text().trimmed().isEmpty() && language->hasAcceptableInput()));
        };
        for (auto *field : {executable, model, language})
            connect(field, &QLineEdit::textChanged, &dialog, refresh);
        if (automatic) connect(automatic, &QCheckBox::toggled, &dialog, refresh);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        dialog.resize(570, dialog.sizeHint().height());
        if (dialog.exec() != QDialog::Accepted) return;

        const auto command = executable->text().trimmed();
        const auto modelPath = model->text().trimmed();
        preferences.setValue("transcription/executable", command);
        preferences.setValue("transcription/model", modelPath);
        if (language->hasAcceptableInput()) preferences.setValue("transcription/language", language->text());
        mediaIndexFile_.reset();
        if (automatic) {
            preferences.setValue("transcription/automatic", automatic->isChecked());
            requestMediaIndex();
            return;
        }
        requestMediaIndex();
        statusBar()->showMessage(tr("Transcribing the source audio..."));
        applyTimelineEdit({"--transcribe-clip", modelPath, "--whisper-cli", command,
                           "--transcript-language", language->text(), "--ffmpeg", ffmpeg_,
                           "--selected-clip", id});
    }

    void enableMcp(bool enabled) {
        if (!enabled) {
            mcp_.stop();
        } else {
            const auto folder = QStandardPaths::writableLocation(QStandardPaths::AppLocalDataLocation);
            const auto problem = mcp_.open(folder.isEmpty() ? QString{} : QDir(folder).filePath("mcp"));
            if (!problem.isEmpty()) {
                const QSignalBlocker blocked(enableMcpAction_);
                enableMcpAction_->setChecked(false);
                QMessageBox::warning(this, tr("Local MCP"), problem);
            }
        }
        copyMcpEndpointAction_->setEnabled(!mcp_.endpointFile().isEmpty());
    }

    QString mcpRevision() const {
        return mcpSession_ + "/" + QString::number(mcpRevisionNumber_);
    }

    QJsonObject mcpPosition() const {
        return {{"revision", mcpRevision()}, {"frames", frames_},
                {"playhead", fps_ > 0 ? std::max(0, position_) / fps_ : 0}};
    }

    void mcpPlan(const QJsonObject &arguments, bool apply, const LocalMcpEndpoint::Reply &reply) {
        if (apply && arguments.value("revision").toString() != mcpRevision()) {
            reply({{"error", tr("The project changed. Inspect the current revision and preview the plan again.")}});
            return;
        }
        const auto steps = arguments.value("steps").toArray();
        const auto data = QJsonDocument(QJsonObject{{"steps", steps}}).toJson(QJsonDocument::Compact);
        if (steps.isEmpty() || steps.size() > 100 || data.size() > 256 * 1024) {
            reply({{"error", tr("An edit plan needs 1 to 100 steps and must fit within 256 KiB.")}});
            return;
        }
        if (!apply && mcpPreviewJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already checking an edit plan.")}});
            return;
        }
        QTemporaryFile plan(workspace_.filePath("mcp-plan-XXXXXX.json"));
        if (!plan.open() || plan.write(data) != data.size() || !plan.flush()) {
            reply({{"error", tr("Could not prepare the MCP edit plan.")}});
            return;
        }
        const auto filename = plan.fileName();
        plan.setAutoRemove(false);
        plan.close();
        if (apply) {
            mcpLoadReply_ = reply;
            activePlanFile_ = filename;
            statusBar()->showMessage(tr("Applying MCP edit plan..."));
            if (!applyTimelineEdit({"--apply-magic-plan", filename})) {
                mcpLoadReply_ = {};
                activePlanFile_.clear();
                QFile::remove(filename);
                reply({{"error", tr("Could not start the edit plan.")}});
            }
            return;
        }

        mcpPreviewRevision_ = mcpRevision();
        mcpPreviewFile_ = filename;
        mcpPreviewReply_ = reply;
        run(mcpPreviewJob_, {room_, "--preview-magic-plan", filename});
    }

    void applyMcpPlanStep(const QString &tool, QJsonObject arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto revision = arguments.take("revision");
        arguments.insert("tool", tool);
        mcpPlan({{"steps", QJsonArray{arguments}}, {"revision", revision.isUndefined() ? QJsonValue(mcpRevision()) : revision}},
                true, reply);
    }

    void finishMcpPreview(bool ok) {
        QFile::remove(std::exchange(mcpPreviewFile_, {}));
        const auto reply = std::exchange(mcpPreviewReply_, {});
        auto result = QJsonDocument::fromJson(mcpPreviewJob_.readAllStandardOutput()).object();
        if (ok && result.contains("steps")) {
            result.insert("revision", mcpPreviewRevision_);
            reply({{"result", result}});
        } else {
            reply({{"error", backendError(mcpPreviewJob_)}});
        }
        if (closing_) operationFinished();
    }

    std::unique_ptr<QTemporaryFile> prepareCutOptions(const QJsonObject &options) {
        const auto data = QJsonDocument(options).toJson(QJsonDocument::Compact);
        auto input = std::make_unique<QTemporaryFile>(workspace_.filePath("auto-cut-XXXXXX.json"));
        if (data.size() > 32 * 1024 || !input->open() || input->write(data) != data.size() || !input->flush())
            return {};
        input->close();
        return input;
    }

    void autoEditMcp(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already analyzing media.")}});
            return;
        }
        auto options = arguments;
        const auto preview = options.take("preview");
        const auto revision = options.take("revision");
        if (!revision.isUndefined() && revision.toString() != mcpRevision()) {
            reply({{"error", tr("The project changed. Inspect the current revision and try again.")}});
            return;
        }
        if (!preview.isUndefined() && !preview.isBool()) {
            reply({{"error", tr("Preview must be true or false.")}});
            return;
        }
        mcpCutOptions_ = prepareCutOptions(options);
        if (!mcpCutOptions_) {
            reply({{"error", tr("Could not prepare the automatic edit options.")}});
            return;
        }
        mcpCutPreview_ = preview.toBool();
        mcpAnalysisRevision_ = mcpRevision();
        mcpAnalysisReply_ = reply;
        run(mcpAnalysisJob_, {room_, "--suggest-library-cut", mcpCutOptions_->fileName(), "--ffmpeg", ffmpeg_});
    }

    void analyzeMcpMedia(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already analyzing a source.")}});
            return;
        }
        const auto asset = arguments.value("asset_id").toString();
        const auto window = arguments.value("moment_length");
        const auto length = window.toDouble(2.0);
        if (asset.isEmpty() || (!window.isUndefined() && !window.isDouble())
            || !std::isfinite(length) || length <= 0) {
            reply({{"error", tr("Choose a library item and a valid time for its analysis.")}});
            return;
        }
        mcpAnalysisRevision_ = mcpRevision();
        mcpAnalysisReply_ = reply;
        run(mcpAnalysisJob_, {room_, "--analyze-media", asset, "--moment-length",
                             QString::number(length, 'g', 12), "--ffmpeg", ffmpeg_});
    }

    void searchMcpLibrary(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already analyzing media.")}});
            return;
        }
        const auto shows = arguments.value("shows");
        const auto said = arguments.value("said");
        if ((!shows.isUndefined() && !shows.isString()) || (!said.isUndefined() && !said.isString())
            || (shows.toString().trimmed().isEmpty() && said.toString().trimmed().isEmpty())) {
            reply({{"error", tr("Enter what the source shows or what someone says.")}});
            return;
        }
        const auto query = QJsonDocument(QJsonObject{{"shows", shows.toString()}, {"said", said.toString()}});
        QStringList options{room_, "--search-library", QString::fromUtf8(query.toJson(QJsonDocument::Compact))};
        if (!said.toString().trimmed().isEmpty()) options << transcriptCacheArguments();
        QSettings settings;
        const auto model = settings.value("sceneSearch/model").toString().trimmed();
        const auto executable = settings.value("sceneSearch/python").toString().trimmed();
        const bool pictures = !shows.toString().trimmed().isEmpty() && !model.isEmpty() && !executable.isEmpty();
        if (pictures) options << "--scene-model" << model << "--ffmpeg" << ffmpeg_;
        mcpAnalysisRevision_ = mcpRevision();
        mcpAnalysisReply_ = reply;
        run(mcpAnalysisJob_, options, pictures ? executable : QString{});
    }

    void getMcpTranscript(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already analyzing media.")}});
            return;
        }
        const auto asset = arguments.value("asset_id").toString();
        const auto words = arguments.value("words");
        if (asset.isEmpty() || (!words.isUndefined() && !words.isBool())) {
            reply({{"error", tr("Choose a library item and whether to include word times.")}});
            return;
        }
        QStringList options{room_, "--get-transcript", asset};
        if (words.toBool()) options << "--transcript-words";
        const auto cache = transcriptCacheArguments();
        if (!cache.isEmpty()) {
            mcpTranscriptActive_ = std::make_unique<QTemporaryFile>(workspace_.filePath("mcp-speech-XXXXXX.active"));
            if (!mcpTranscriptActive_->open()) {
                mcpTranscriptActive_.reset();
                reply({{"error", tr("Could not prepare source transcription.")}});
                return;
            }
            mcpTranscriptActive_->close();
            QSettings settings;
            options << cache << "--transcript-index-active" << mcpTranscriptActive_->fileName()
                    << "--whisper-cli" << settings.value("transcription/executable", QStringLiteral("whisper-cli")).toString()
                    << "--ffmpeg" << ffmpeg_;
        }
        mcpAnalysisRevision_ = mcpRevision();
        mcpAnalysisReply_ = reply;
        run(mcpAnalysisJob_, options);
    }

    void readMcpFrame(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already analyzing media.")}});
            return;
        }
        if (frames_ < 1 || fps_ <= 0) {
            reply({{"error", tr("The timeline is empty.")}});
            return;
        }
        const auto time = arguments.value("time");
        if (!time.isUndefined() && (!time.isDouble() || !std::isfinite(time.toDouble()) || time.toDouble() < 0)) {
            reply({{"error", tr("Choose a non-negative timeline time.")}});
            return;
        }
        const int number = time.isUndefined()
            ? std::clamp(position_, 0, frames_ - 1)
            : qRound(std::min(time.toDouble() * fps_, static_cast<double>(frames_ - 1)));
        mcpFrameFiles_ = std::make_unique<QTemporaryDir>(workspace_.filePath("mcp-frame-XXXXXX"));
        if (!mcpFrameFiles_->isValid()) {
            mcpFrameFiles_.reset();
            reply({{"error", tr("Could not prepare the timeline frame.")}});
            return;
        }
        mcpFrameInfo_ = {{"frame", number}, {"time", number / fps_}};
        mcpAnalysisRevision_ = mcpRevision();
        mcpAnalysisReply_ = reply;
        run(mcpAnalysisJob_, {room_, "--render", mcpFrameFiles_->filePath("frame.png"), "--frame", QString::number(number),
                             "--melt", melt_, "--ffmpeg", ffmpeg_, "--ffprobe", ffprobe_});
    }

    void lookAtMcpMedia(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisJob_.state() != QProcess::NotRunning) {
            reply({{"error", tr("Editroom is already analyzing media.")}});
            return;
        }
        const auto asset = arguments.value("asset_id").toString();
        const auto count = arguments.value("frames");
        const auto requested = arguments.value("times");
        const auto samples = count.toDouble(6);
        if (asset.isEmpty() || (!count.isUndefined() && (!count.isDouble() || samples != std::floor(samples)))
            || samples < 1 || samples > 12 || (!requested.isUndefined() && !requested.isArray())) {
            reply({{"error", tr("Choose a library item and one to twelve source pictures.")}});
            return;
        }
        QStringList options{room_, "--look-at-media", asset, "--source-frame-count", QString::number(static_cast<int>(samples)),
                            "--ffmpeg", ffmpeg_};
        if (!requested.isUndefined()) {
            const auto times = requested.toArray();
            if (times.isEmpty() || times.size() > 12) {
                reply({{"error", tr("Choose one to twelve source times.")}});
                return;
            }
            options << "--source-times";
            for (const auto &time : times) {
                if (!time.isDouble() || !std::isfinite(time.toDouble()) || time.toDouble() < 0) {
                    reply({{"error", tr("Source times must be non-negative numbers.")}});
                    return;
                }
                options << QString::number(time.toDouble(), 'g', 12);
            }
        }
        mcpSourceSheet_ = true;
        mcpAnalysisRevision_ = mcpRevision();
        mcpAnalysisReply_ = reply;
        run(mcpAnalysisJob_, options);
    }

    void replyMcpImage(const QImage &image, QJsonObject result, const LocalMcpEndpoint::Reply &reply) {
        if (image.isNull()) {
            reply({{"error", tr("Could not read the rendered image.")}});
            return;
        }
        QByteArray png;
        QBuffer buffer(&png);
        if (!buffer.open(QIODevice::WriteOnly) || !image.save(&buffer, "PNG")) {
            reply({{"error", tr("Could not encode the rendered image.")}});
            return;
        }
        result.insert("revision", mcpAnalysisRevision_);
        result.insert("width", image.width());
        result.insert("height", image.height());
        result.insert("image", QString::fromLatin1(png.toBase64()));
        reply({{"result", result}});
    }

    void replyMcpSourceSheet(QJsonObject source, const LocalMcpEndpoint::Reply &reply) {
        if (mcpAnalysisRevision_ == mcpRevision()) {
            const auto note = readMediaNote(mcpMediaPath(source.value("asset_id").toString()));
            if (!note.isEmpty()) source.insert("notes", note);
        }
        const auto frames = source.take("frames").toArray();
        if (frames.isEmpty() || frames.size() > 12) {
            reply({{"error", tr("Could not read the source pictures.")}});
            return;
        }
        const auto frameImage = [](const QJsonObject &frame) {
            return QImage::fromData(QByteArray::fromBase64(frame.value("image").toString().toLatin1()), "PNG");
        };
        if (source.value("still").toBool()) {
            source.insert("times", QJsonArray{0});
            replyMcpImage(frameImage(frames.at(0).toObject()), source, reply);
            return;
        }
        constexpr int tileWidth = 320;
        constexpr int tileHeight = 180;
        constexpr int labelHeight = 26;
        const int count = frames.size();
        const int columns = std::min(count, 3);
        const int rows = (count + columns - 1) / columns;
        QImage sheet(columns * tileWidth, rows * (tileHeight + labelHeight), QImage::Format_RGB32);
        sheet.fill(QColor(24, 27, 32));
        QJsonArray times;
        QPainter painter(&sheet);
        painter.setRenderHint(QPainter::SmoothPixmapTransform);
        painter.setPen(Qt::white);
        QFont labelFont = painter.font();
        labelFont.setPixelSize(16);
        painter.setFont(labelFont);
        for (int index = 0; index < count; ++index) {
            const auto frame = frames.at(index).toObject();
            const auto image = frameImage(frame);
            if (image.isNull() || !frame.value("time").isDouble()) {
                reply({{"error", tr("Could not decode a source picture.")}});
                return;
            }
            const int x = index % columns * tileWidth;
            const int y = index / columns * (tileHeight + labelHeight);
            const auto size = image.size().scaled(tileWidth, tileHeight, Qt::KeepAspectRatio);
            painter.drawImage(QRect(x + (tileWidth - size.width()) / 2, y + (tileHeight - size.height()) / 2,
                                    size.width(), size.height()), image);
            const auto at = frame.value("time").toDouble();
            times.append(at);
            painter.drawText(QRect(x + 8, y + tileHeight, tileWidth - 16, labelHeight),
                             Qt::AlignVCenter | Qt::AlignLeft, tr("%1 s").arg(at, 0, 'f', 3));
        }
        painter.end();
        source.insert("times", times);
        source.insert("columns", columns);
        replyMcpImage(sheet, source, reply);
    }

    void replyMcpFrame(const QString &filename, const LocalMcpEndpoint::Reply &reply) {
        QImage image(filename, "PNG");
        if (std::max(image.width(), image.height()) > 640)
            image = image.scaled(640, 640, Qt::KeepAspectRatio, Qt::SmoothTransformation);
        replyMcpImage(image, mcpFrameInfo_, reply);
    }

    void finishMcpAnalysis(bool ok) {
        const auto reply = std::exchange(mcpAnalysisReply_, {});
        const auto cutPreview = std::exchange(mcpCutPreview_, {});
        const auto sheet = std::exchange(mcpSourceSheet_, false);
        mcpCutOptions_.reset();
        mcpTranscriptActive_.reset();
        if (const auto frame = std::move(mcpFrameFiles_)) {
            if (ok) replyMcpFrame(frame->filePath("frame.png"), reply);
            else reply({{"error", backendError(mcpAnalysisJob_)}});
            if (closing_) operationFinished();
            return;
        }
        auto result = QJsonDocument::fromJson(mcpAnalysisJob_.readAllStandardOutput()).object();
        if (ok && !result.isEmpty() && sheet) {
            replyMcpSourceSheet(result, reply);
        } else if (ok && !result.isEmpty()) {
            result.insert("revision", mcpAnalysisRevision_);
            if (!cutPreview || *cutPreview) {
                reply({{"result", result}});
            } else if (reply.connected() && !closing_) {
                if (!openButton_->isEnabled() || QApplication::activeModalWidget())
                    reply({{"error", tr("Editroom became busy while preparing the automatic edit.")}});
                else
                    mcpPlan(result, true, reply);
            }
        } else {
            reply({{"error", backendError(mcpAnalysisJob_)}});
        }
        if (closing_) operationFinished();
    }

    void importMcpMedia(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto paths = arguments.value("paths").toArray();
        if (paths.isEmpty()) {
            reply({{"error", tr("Choose files or folders to add to the media library.")}});
            return;
        }
        QStringList options;
        for (const auto &path : paths) {
            if (!path.isString() || path.toString().trimmed().isEmpty()) {
                reply({{"error", tr("Specify each library path as a non-empty string.")}});
                return;
            }
            options << "--import-library-path" << path.toString();
        }
        const auto target = nextWorkingCopy();
        if (target.isEmpty()) {
            reply({{"error", tr("Could not start importing media.")}});
            return;
        }
        pendingImport_.clear();
        folderImport_ = true;
        statusBar()->showMessage(tr("Importing media..."));
        QStringList command{room_, "--save-copy", target, "--ffprobe", ffprobe_};
        command << options;
        mcpLoadReply_ = reply;
        loadProject(LoadMode::Import, target, position_, command);
    }

    QString mcpMediaPath(const QString &assetId) const {
        for (int index = 0; index < mediaList_->count(); ++index) {
            const auto *item = mediaList_->item(index);
            if (item->data(AssetIdRole).toString().compare(assetId, Qt::CaseInsensitive) == 0)
                return item->data(AssetPathRole).toString();
        }
        return {};
    }

    QString mediaNoteFile(const QString &source) const {
        if (source.isEmpty()) return {};
        const QFileInfo file(source);
        const auto canonical = file.canonicalFilePath();
        if (canonical.isEmpty() || !file.isFile()) return {};
        const auto data = QStandardPaths::writableLocation(QStandardPaths::AppLocalDataLocation);
        if (data.isEmpty()) return {};
        const QJsonArray version{canonical, QString::number(file.size()),
                                 QString::number(file.lastModified().toMSecsSinceEpoch())};
        const auto key = QCryptographicHash::hash(QJsonDocument(version).toJson(QJsonDocument::Compact),
                                                   QCryptographicHash::Sha256).toHex();
        return QDir(data).filePath("media-notes/" + QString::fromLatin1(key) + ".txt");
    }

    QString readMediaNote(const QString &source) const {
        const auto filename = mediaNoteFile(source);
        if (filename.isEmpty()) return {};
        QFile note(filename);
        if (!note.open(QIODevice::ReadOnly)) return {};
        return QString::fromUtf8(note.readAll());
    }

    QJsonArray mediaWithNotes(const QJsonArray &assets) const {
        QHash<QString, QString> paths;
        for (int index = 0; index < mediaList_->count(); ++index) {
            const auto *item = mediaList_->item(index);
            paths.insert(item->data(AssetIdRole).toString().toLower(), item->data(AssetPathRole).toString());
        }
        QJsonArray media;
        for (const auto &entry : assets) {
            auto asset = entry.toObject();
            const auto note = readMediaNote(paths.value(asset.value("id").toString().toLower()));
            if (!note.isEmpty()) asset.insert("notes", note);
            media.append(asset);
        }
        return media;
    }

    void saveMcpMediaNote(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto id = arguments.value("asset_id").toString();
        const auto text = arguments.value("notes").toString().trimmed();
        if (id.isEmpty() || text.isEmpty()) {
            reply({{"error", tr("Choose a library item and enter notes about the source.")}});
            return;
        }
        const auto filename = mediaNoteFile(mcpMediaPath(id));
        if (filename.isEmpty()) {
            reply({{"error", tr("Choose a library item with a reachable source file.")}});
            return;
        }
        QTextBoundaryFinder boundaries(QTextBoundaryFinder::Grapheme, text);
        int limit = 0;
        for (int count = 0; count < 800 && limit < text.size(); ++count)
            limit = boundaries.toNextBoundary();
        const auto bounded = text.left(limit);
        const auto utf8 = bounded.toUtf8();
        QSaveFile file(filename);
        if (!QDir().mkpath(QFileInfo(filename).absolutePath()) || !file.open(QIODevice::WriteOnly)
            || file.write(utf8) != utf8.size() || !file.commit()) {
            reply({{"error", tr("Could not save the note on this computer.")}});
            return;
        }
        reply({{"result", QJsonObject{{"asset_id", id}, {"notes", bounded}, {"revision", mcpRevision()}}}});
    }

    void applyMcpTimelineEdit(const QStringList &switches, const QJsonObject &arguments,
                              const LocalMcpEndpoint::Reply &reply) {
        const auto revision = arguments.value("revision");
        if (!revision.isUndefined() && revision.toString() != mcpRevision()) {
            reply({{"error", tr("The project changed. Inspect the current revision before editing.")}});
            return;
        }
        mcpLoadReply_ = reply;
        if (!applyTimelineEdit(switches)) {
            mcpLoadReply_ = {};
            reply({{"error", tr("Could not start the timeline edit.")}});
        }
    }

    void setMcpEffects(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
        QStringList options{"--set-effects", json};
        if (arguments.contains("voice_isolation")) {
            QSettings settings;
            const auto model = settings.value("voiceIsolation/model").toString();
            const auto cache = QStandardPaths::writableLocation(QStandardPaths::AppLocalDataLocation);
            if (!model.isEmpty() && !cache.isEmpty())
                options << "--voice-model" << model << "--voice-cache" << QDir(cache).filePath("voice-isolation")
                        << "--voice-separator"
                        << settings.value("voiceIsolation/executable", QStringLiteral("sherpa-onnx-offline-source-separation")).toString()
                        << "--ffmpeg" << ffmpeg_;
        }
        applyMcpClipEdit(options, arguments, reply);
    }

    void setMcpTitleStyle(QJsonObject arguments, const LocalMcpEndpoint::Reply &reply) {
        if (arguments.contains("font")) {
            const auto value = arguments.value("font");
            if (!value.isString()) {
                reply({{"error", tr("Choose a font name.")}});
                return;
            }
            const auto font = value.toString().trimmed();
            if (!font.isEmpty() && font.compare("system", Qt::CaseInsensitive) != 0) {
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
                const auto installed = QFontDatabase::families();
#else
                const auto installed = QFontDatabase().families();
#endif
                const auto match = std::find_if(installed.begin(), installed.end(), [&](const QString &family) {
                    return family.compare(font, Qt::CaseInsensitive) == 0;
                });
                if (match == installed.end()) {
                    reply({{"error", tr("The font %1 is unavailable. Choose an installed font or System.").arg(font)}});
                    return;
                }
                arguments.insert("font", *match);
            }
        }
        const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
        applyMcpClipEdit({"--set-title-style", json}, arguments, reply);
    }

    void setMcpCaptions(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
        QStringList options{"--set-captions", json};
        if (!arguments.value("remove").toBool()) {
            const auto cache = transcriptCacheArguments();
            if (!cache.isEmpty()) {
                QSettings settings;
                options << cache << "--whisper-cli"
                        << settings.value("transcription/executable", QStringLiteral("whisper-cli")).toString()
                        << "--ffmpeg" << ffmpeg_;
            }
        }
        applyMcpTimelineEdit(options, arguments, reply);
    }

    void applyMcpClipEdit(QStringList options, const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto clip = arguments.value("clip_id").toString().trimmed();
        if (clip.isEmpty()) {
            reply({{"error", tr("Choose a timeline clip by ID.")}});
            return;
        }
        options << "--selected-clip" << clip;
        applyMcpTimelineEdit(options, arguments, reply);
    }

    void applyMcpJsonEdit(const QString &option, const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        auto settings = arguments;
        settings.remove("revision");
        const auto json = QString::fromUtf8(QJsonDocument(settings).toJson(QJsonDocument::Compact));
        applyMcpTimelineEdit({option, json}, arguments, reply);
    }

    void setMcpRange(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        const auto start = arguments.value("in");
        const auto end = arguments.value("out");
        const auto clear = arguments.value("clear");
        const auto revision = arguments.value("revision");
        const auto validTime = [this](const QJsonValue &value) {
            return value.isUndefined() || (value.isDouble() && std::isfinite(value.toDouble())
                && value.toDouble() >= 0 && value.toDouble() <= frames_ / fps_);
        };
        if (!revision.isUndefined() && revision.toString() != mcpRevision()) {
            reply({{"error", tr("The project changed. Inspect the current revision before setting the range.")}});
            return;
        }
        if ((!clear.isUndefined() && !clear.isBool())
            || (!clear.toBool() && (!frames_ || (start.isUndefined() && end.isUndefined())
                                  || !validTime(start) || !validTime(end)))) {
            reply({{"error", tr("Give an in point or out point within the timeline, or clear the range.")}});
            return;
        }
        int first = in_;
        int last = out_;
        if (clear.toBool()) {
            first = last = -1;
        } else {
            if (!start.isUndefined()) first = qRound(start.toDouble() * fps_);
            if (!end.isUndefined()) last = qRound(end.toDouble() * fps_);
            if (last >= 0 && first >= last) {
                if (start.isUndefined()) first = -1;
                else if (end.isUndefined()) last = -1;
            }
            if (std::max(0, first) >= (last < 0 ? frames_ : last)) {
                reply({{"error", tr("The out point must be after the in point.")}});
                return;
            }
        }
        setMarkedRange(first, last, true);
        auto result = mcpPosition();
        result.insert("in", hasRange() ? QJsonValue(rangeStart() / fps_) : QJsonValue(QJsonValue::Null));
        result.insert("out", hasRange() ? QJsonValue(rangeEnd() / fps_) : QJsonValue(QJsonValue::Null));
        reply({{"result", result}});
    }

    QJsonObject enqueueExport(const QString &filename, bool rangeOnly, const QStringList &settings,
                             bool fromMcp, const LocalMcpEndpoint::Reply &waitReply = {}) {
        const auto output = QFileInfo(filename).absoluteFilePath();
        QStringList arguments{room_};
        if (output.endsWith(".fcpxml", Qt::CaseInsensitive)) {
            arguments << "--export-fcpxml" << output << ("--project-title=" + QFileInfo(document_).completeBaseName());
        } else {
            arguments << "--render" << output << "--melt" << melt_ << "--ffmpeg" << ffmpeg_
                      << "--ffprobe" << ffprobe_;
            if (fromMcp) {
                arguments << settings << "--export-report";
            } else {
                if (output.endsWith(".mp4", Qt::CaseInsensitive) && (exportShape_ != "original" || exportSize_))
                    arguments << "--video-framing" << exportShape_ << QString::number(exportSize_)
                              << QString::number(exportCenter_.x()) << QString::number(exportCenter_.y());
                if (const auto *target = loudnessTargets_->checkedAction(); target && target->data().isValid())
                    arguments << "--loudness-target" << target->data().toString();
            }
            if (rangeOnly)
                arguments << "--export-range" << QString::number(rangeStart()) << QString::number(rangeEnd());
        }
        const auto id = QString::number(++exportSerial_);
        const bool idle = exportJob_.state() == QProcess::NotRunning && exportQueue_.empty() && !activeExport_;
        const QJsonObject accepted{{"id", id}, {"file", output}, {"revision", mcpRevision()},
                                   {"status", idle ? "running" : "waiting"}};
        exportQueue_.push_back({accepted, arguments, fromMcp, waitReply});
        if (waitReply) {
            QTimer::singleShot(240000, this, [this, id] {
                if (activeExport_ && activeExport_->report.value("id").toString() == id) {
                    if (const auto reply = std::exchange(activeExport_->waitReply, {})) reply({{"result", activeExport_->report}});
                    return;
                }
                for (auto &entry : exportQueue_) {
                    if (entry.report.value("id").toString() != id) continue;
                    if (const auto reply = std::exchange(entry.waitReply, {})) reply({{"result", entry.report}});
                    break;
                }
            });
        }
        startNextExport();
        return accepted;
    }

    void startNextExport() {
        if (exportJob_.state() != QProcess::NotRunning || activeExport_ || exportQueue_.empty()) return;
        activeExport_ = std::move(exportQueue_.front());
        exportQueue_.pop_front();
        activeExport_->report.insert("status", "running");
        const auto filename = activeExport_->report.value("file").toString();
        statusBar()->showMessage(tr("Exporting %1...").arg(QFileInfo(filename).fileName()));
        run(exportJob_, activeExport_->arguments);
        updateActions();
    }

    QJsonArray exportStatuses() const {
        QJsonArray items;
        if (activeExport_) items.append(activeExport_->report);
        for (const auto &entry : exportQueue_) items.append(entry.report);
        for (const auto &entry : exportHistory_) items.append(entry);
        return items;
    }

    QString unusedExportPath(const QString &title, const QString &extension) const {
        auto name = title.trimmed();
        name.replace(QRegularExpression(R"([<>:"/\\|?*\x00-\x1f])"), "-");
        name.remove(QRegularExpression("[. ]+$"));
        if (name.isEmpty()) name = QStringLiteral("Editroom");
        const QRegularExpression reserved(R"(^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$))",
                                          QRegularExpression::CaseInsensitiveOption);
        if (reserved.match(name).hasMatch()) name.prepend('_');
        const auto last = QSettings().value("export/folder").toString();
        const QDir folder(!last.isEmpty() && QFileInfo(last).isDir() ? last : QFileInfo(document_).absolutePath());
        const auto inUse = [&](const QJsonObject &entry, const QString &file) {
            return entry.value("file").toString().compare(file,
#ifdef Q_OS_WIN
                     Qt::CaseInsensitive
#else
                     Qt::CaseSensitive
#endif
                   ) == 0;
        };
        auto file = folder.filePath(name + extension);
        int index = 1;
        for (;;) {
            const QFileInfo info(file);
            const bool reservedByJob = (activeExport_ && inUse(activeExport_->report, file))
                || std::any_of(exportQueue_.begin(), exportQueue_.end(),
                               [&](const QueuedExport &entry) { return inUse(entry.report, file); });
            if (!info.exists() && !info.isSymLink() && !reservedByJob) return file;
            file = folder.filePath(QString("%1 %2%3").arg(name).arg(++index).arg(extension));
        }
    }

    void exportMcp(const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (!frames_) {
            reply({{"error", tr("The timeline is empty.")}});
            return;
        }
        const auto setting = [&](const QString &key, const QString &initial) {
            const auto value = arguments.value(key);
            return value.isUndefined() ? initial : value.toString();
        };
        const auto format = setting("format", "video");
        const auto shape = setting("shape", "original");
        const auto codec = setting("codec", "h264");
        const auto quality = setting("quality", "high");
        if ((format != "video" && format != "audio")
            || !QStringList{"original", "vertical", "square", "portrait"}.contains(shape)
            || (codec != "h264" && codec != "hevc") || (quality != "high" && quality != "web")) {
            reply({{"error", tr("Choose a supported format, picture shape, codec and export quality.")}});
            return;
        }
        const auto valid = [](const QJsonValue &value, double min, double max) {
            return value.isUndefined() || (value.isDouble() && std::isfinite(value.toDouble())
                && value.toDouble() >= min && value.toDouble() <= max);
        };
        const auto height = arguments.value("height");
        const auto x = arguments.value("reframe_x");
        const auto y = arguments.value("reframe_y");
        const auto loudness = arguments.value("loudness");
        const auto audio = arguments.value("include_audio");
        const auto range = arguments.value("range_only");
        const auto wait = arguments.value("wait");
        const auto name = arguments.value("name");
        if (!valid(height, 144, 4320) || (height.isDouble() && height.toInt(-1) < 0)
            || !valid(x, 0, 1) || !valid(y, 0, 1) || !valid(loudness, -40, -5)
            || (!audio.isUndefined() && !audio.isBool()) || (!range.isUndefined() && !range.isBool())
            || (!wait.isUndefined() && !wait.isBool())
            || (!name.isUndefined() && (!name.isString() || name.toString().size() > 120))) {
            reply({{"error", tr("Check the export height, crop center, loudness and file name.")}});
            return;
        }
        if (range.toBool() && !hasRange()) {
            reply({{"error", tr("Set an in/out range before exporting it.")}});
            return;
        }
        const auto &tracks = timeline_->tracks();
        const bool video = format == "video";
        if (!video && !std::any_of(tracks.begin(), tracks.end(),
                                   [](const TimelineTrack &track) { return !track.video && !track.clips.empty(); })) {
            reply({{"error", tr("The timeline has no audio clips.")}});
            return;
        }
        QStringList settings;
        if (video) {
            settings << "--video-codec" << codec << "--export-quality" << quality;
            if (shape != "original" || !height.isUndefined())
                settings << "--video-framing" << shape << QString::number(height.toInt())
                         << QString::number(x.toDouble(0.5), 'g', 12) << QString::number(y.toDouble(0.5), 'g', 12);
            if (!audio.toBool(true)) settings << "--no-export-audio";
        }
        if (!loudness.isUndefined())
            settings << ("--loudness-target=" + QString::number(loudness.toDouble(), 'g', 12));
        const auto filename = unusedExportPath(name.toString().trimmed().isEmpty() ?
            QFileInfo(document_).completeBaseName() : name.toString(), video ? ".mp4" : ".wav");
        const auto result = enqueueExport(filename, range.toBool(), settings, true, wait.toBool() ? reply : LocalMcpEndpoint::Reply{});
        if (!wait.toBool()) reply({{"result", result}});
    }

    QList<QPair<QString, QString>> builtInLooks() const {
        return {{tr("Warm film"), "Warm film"}, {tr("Golden hour"), "Golden hour"},
                {tr("Film print"), "Film print"}, {tr("Teal and orange"), "Teal and orange"},
                {tr("Pastel"), "Pastel"}, {tr("Bleach bypass"), "Bleach bypass"},
                {tr("Mono"), "Mono"}, {tr("Cool night"), "Cool night"}};
    }

    void runMcpTool(const QString &tool, const QJsonObject &arguments, const LocalMcpEndpoint::Reply &reply) {
        if (closing_ || !openButton_->isEnabled() || QApplication::activeModalWidget()) {
            reply({{"error", tr("Editroom is busy with another edit or dialog.")}});
            return;
        }
        if (tool == "list_looks") {
            QJsonArray looks;
            for (const auto &look : builtInLooks()) looks.append(look.second);
            reply({{"result", QJsonObject{{"looks", looks}}}});
            return;
        }
        if (room_.isEmpty()) {
            reply({{"error", tr("Open an Editroom project first.")}});
            return;
        }
        if (tool == "get_project" || tool == "list_media") {
            QFile file(room_);
            if (!file.open(QIODevice::ReadOnly)) {
                reply({{"error", tr("Could not read the open project.")}});
                return;
            }
            auto project = QJsonDocument::fromJson(file.readAll()).object().value("project").toObject();
            if (project.isEmpty()) {
                reply({{"error", tr("Could not read the open project.")}});
                return;
            }
            auto result = mcpPosition();
            if (tool == "get_project") {
                if (in_ < 0) project.remove("inPoint");
                else project.insert("inPoint", in_ / fps_);
                if (out_ < 0) project.remove("outPoint");
                else project.insert("outPoint", out_ / fps_);
                result.insert("project", project);
            } else {
                result.insert("media", mediaWithNotes(project.value("assets").toArray()));
            }
            reply({{"result", result}});
        } else if (tool == "auto_edit") {
            autoEditMcp(arguments, reply);
        } else if (tool == "download_media") {
            const auto folder = QFileInfo(document_).dir().filePath("Downloaded Music");
            const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
            applyMcpTimelineEdit({"--download-media", folder, json, "--ffprobe", ffprobe_}, arguments, reply);
        } else if (tool == "import_media") {
            importMcpMedia(arguments, reply);
        } else if (tool == "note_media") {
            saveMcpMediaNote(arguments, reply);
        } else if (tool == "look_at_media") {
            lookAtMcpMedia(arguments, reply);
        } else if (tool == "get_frame") {
            readMcpFrame(arguments, reply);
        } else if (tool == "search_media") {
            searchMcpLibrary(arguments, reply);
        } else if (tool == "get_transcript") {
            getMcpTranscript(arguments, reply);
        } else if (tool == "analyze_media") {
            analyzeMcpMedia(arguments, reply);
        } else if (tool == "add_clip") {
            auto options = arguments;
            const auto revision = options.take("revision");
            if (!revision.isUndefined() && revision.toString() != mcpRevision()) {
                reply({{"error", tr("The project changed. Inspect the current revision before adding a clip.")}});
                return;
            }
            mcpLoadReply_ = reply;
            const auto json = QString::fromUtf8(QJsonDocument(options).toJson(QJsonDocument::Compact));
            if (!applyTimelineEdit({"--place-source", json})) {
                mcpLoadReply_ = {};
                reply({{"error", tr("Could not start placing the source range.")}});
            }
        } else if (tool == "preview_edit_plan" || tool == "apply_edit_plan") {
            mcpPlan(arguments, tool == "apply_edit_plan", reply);
        } else if (tool == "export") {
            exportMcp(arguments, reply);
        } else if (tool == "export_status") {
            reply({{"result", QJsonObject{{"exports", exportStatuses()}}}});
        } else if (tool == "add_solid") {
            applyMcpJsonEdit("--insert-solid", arguments, reply);
        } else if (tool == "set_solid_color") {
            const auto color = arguments.value("color").toString().trimmed();
            if (color.isEmpty()) {
                reply({{"error", tr("Specify a hexadecimal solid color.")}});
                return;
            }
            applyMcpClipEdit({"--solid-color=" + color}, arguments, reply);
        } else if (tool == "set_transform") {
            const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
            applyMcpClipEdit({"--set-transform", json}, arguments, reply);
        } else if (tool == "split_clip" || tool == "set_speed" || tool == "set_sequence"
                   || tool == "set_transition" || tool == "add_title" || tool == "move_clip"
                   || tool == "delete_clips") {
            applyMcpPlanStep(tool, arguments, reply);
        } else if (tool == "trim_clip") {
            const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
            applyMcpClipEdit({"--trim-clip", json}, arguments, reply);
        } else if (tool == "set_effects") {
            setMcpEffects(arguments, reply);
        } else if (tool == "set_title_style") {
            setMcpTitleStyle(arguments, reply);
        } else if (tool == "set_captions") {
            setMcpCaptions(arguments, reply);
        } else if (tool == "set_audio") {
            const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
            applyMcpClipEdit({"--set-audio", json}, arguments, reply);
        } else if (tool == "set_speed_ramp") {
            const auto json = QString::fromUtf8(QJsonDocument(arguments).toJson(QJsonDocument::Compact));
            applyMcpClipEdit({"--set-speed-ramp", json}, arguments, reply);
        } else if (tool == "set_grade") {
            applyMcpJsonEdit("--set-grades", arguments, reply);
        } else if (tool == "reverse_clip") {
            applyMcpClipEdit({"--reverse-clip"}, arguments, reply);
        } else if (tool == "detach_audio") {
            applyMcpClipEdit({"--detach-audio"}, arguments, reply);
        } else if (tool == "freeze_frame") {
            QJsonObject timing;
            for (const auto *field : {"at", "seconds"})
                if (arguments.contains(field)) timing.insert(field, arguments.value(field));
            const auto json = QString::fromUtf8(QJsonDocument(timing).toJson(QJsonDocument::Compact));
            applyMcpClipEdit({"--freeze-at", json}, arguments, reply);
        } else if (tool == "duplicate_clip") {
            const auto start = arguments.value("start");
            if (start.isUndefined()) {
                applyMcpClipEdit({"--duplicate"}, arguments, reply);
            } else if (start.isDouble() && std::isfinite(start.toDouble()) && start.toDouble() >= 0) {
                applyMcpClipEdit({"--duplicate-at", QString::number(start.toDouble(), 'g', 16)}, arguments, reply);
            } else {
                reply({{"error", tr("Choose a nonnegative timeline time for the copy.")}});
            }
        } else if (tool == "add_track") {
            const auto kind = arguments.value("kind").toString();
            if (kind != "video" && kind != "audio") {
                reply({{"error", tr("Choose a video or audio track.")}});
                return;
            }
            applyMcpTimelineEdit({"--add-track", kind}, arguments, reply);
        } else if (tool == "set_track") {
            applyMcpJsonEdit("--set-track", arguments, reply);
        } else if (tool == "set_marker" || tool == "delete_markers") {
            applyMcpJsonEdit(tool == "set_marker" ? "--set-marker" : "--delete-markers", arguments, reply);
        } else if (tool == "set_in_out") {
            setMcpRange(arguments, reply);
        } else if (tool == "save_project") {
            if (document_.isEmpty()) {
                reply({{"error", tr("Save the project to a file in Editroom first.")}});
                return;
            }
            const auto revision = arguments.value("revision");
            if (!revision.isUndefined() && revision.toString() != mcpRevision()) {
                reply({{"error", tr("The project changed. Inspect the current revision before saving.")}});
                return;
            }
            mcpLoadReply_ = reply;
            saveDocument(document_);
        } else if (tool == "history") {
            const auto direction = arguments.value("action").toString();
            if ((direction == "undo" && undoAction_->isEnabled()) || (direction == "redo" && redoAction_->isEnabled())) {
                mcpLoadReply_ = reply;
                restoreRevision(direction == "undo" ? LoadMode::Undo : LoadMode::Redo);
            } else {
                reply({{"error", tr("That history change is unavailable.")}});
            }
        } else if (tool == "playback") {
            const auto action = arguments.value("action").toString();
            const auto time = arguments.value("time").toDouble(-1);
            if (action == "pause") pausePlayback();
            else if (action == "play" && frames_ > 0) {
                if (!playbackWanted_) togglePlayback();
            } else if (action == "seek" && frames_ > 0 && time >= 0 && std::isfinite(time)) {
                seek(qRound(std::min(time * fps_, static_cast<double>(frames_ - 1))));
            } else {
                reply({{"error", tr("Choose play, pause, or a valid timeline time.")}});
                return;
            }
            reply({{"result", mcpPosition()}});
        } else {
            reply({{"error", tr("Unknown MCP tool.")}});
        }
    }


    void buildLibraryCut() {
        if (!autoCutAction_->isEnabled()) return;
        pausePlayback();
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Build a cut from the library"));
        auto *form = new QFormLayout(&dialog);
        auto *duration = new QDoubleSpinBox;
        duration->setObjectName("autoCutDuration");
        duration->setDecimals(3);
        duration->setRange(0, std::numeric_limits<int>::max() / fps_);
        duration->setSuffix(tr(" s"));
        duration->setSpecialValueText(tr("Automatic"));
        form->addRow(tr("Duration"), duration);
        auto *pace = new QComboBox;
        pace->setObjectName("autoCutPace");
        pace->addItem(tr("Calm"), "calm");
        pace->addItem(tr("Normal"), "normal");
        pace->addItem(tr("Fast"), "fast");
        pace->setCurrentIndex(1);
        form->addRow(tr("Pacing"), pace);
        auto *music = new QComboBox;
        music->setObjectName("autoCutMusic");
        music->addItem(tr("Automatic"));
        music->addItem(tr("No music"), QString(""));
        for (int row = 0; row < mediaList_->count(); ++row) {
            const auto *item = mediaList_->item(row);
            if (item->data(AssetKindRole).toString() == "audio" && !item->data(AssetOfflineRole).toBool())
                music->addItem(item->text(), item->data(AssetIdRole));
        }
        form->addRow(tr("Music"), music);
        auto *title = new QLineEdit;
        title->setObjectName("autoCutTitle");
        form->addRow(tr("Title"), title);
        auto *status = new QLabel;
        status->setTextFormat(Qt::PlainText);
        status->setWordWrap(true);
        form->addRow(status);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Cancel);
        auto *generate = buttons->addButton(tr("Generate plan"), QDialogButtonBox::ActionRole);
        generate->setObjectName("generateAutoCut");
        form->addRow(buttons);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);

        std::unique_ptr<QTemporaryFile> input;
        QByteArray plan;
        QProcess job;
        connect(&job, &QProcess::stateChanged, &dialog, [&](QProcess::ProcessState state) {
            const bool ready = state == QProcess::NotRunning;
            generate->setEnabled(ready);
            duration->setEnabled(ready);
            pace->setEnabled(ready);
            music->setEnabled(ready);
            title->setEnabled(ready);
        });
        connectJob(job, [&](bool ok) {
            input.reset();
            plan = job.readAllStandardOutput();
            if (!ok || QJsonDocument::fromJson(plan).object().value("steps").toArray().isEmpty()) {
                status->setText(backendError(job));
                return;
            }
            dialog.accept();
        });
        connect(generate, &QPushButton::clicked, &dialog, [&] {
            QJsonObject options{{"pace", pace->currentData().toString()}, {"title", title->text().trimmed()}};
            if (duration->value() > 0) options.insert("seconds", duration->value());
            if (music->currentIndex() > 0) options.insert("music_id", music->currentData().toString());
            input = prepareCutOptions(options);
            if (!input) {
                status->setText(tr("Could not prepare the automatic edit options."));
                return;
            }
            status->setText(tr("Analyzing sources and building the edit plan..."));
            run(job, {room_, "--suggest-library-cut", input->fileName(), "--ffmpeg", ffmpeg_});
        });
        const bool accepted = dialog.exec() == QDialog::Accepted;
        if (job.state() != QProcess::NotRunning) {
            job.kill();
            job.waitForFinished(1000);
        }
        if (accepted) reviewMagicPlan(plan);
    }

    void describeMagicEdit() {
        if (!describeEditAction_->isEnabled()) return;
        pausePlayback();
        QSettings settings;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Describe an edit"));
        dialog.resize(520, 270);
        auto *layout = new QFormLayout(&dialog);
        auto *request = new QPlainTextEdit;
        request->setObjectName("magicEditRequest");
        request->setPlaceholderText(tr("Add a marker here and put a title at the start"));
        request->setTabChangesFocus(true);
        auto *model = new QLineEdit(settings.value("magic/ollamaModel").toString());
        model->setObjectName("magicOllamaModel");
        model->setMaxLength(128);
        model->setPlaceholderText(tr("Name of an installed model"));
        layout->addRow(tr("Edit request"), request);
        layout->addRow(tr("Local Ollama model"), model);
        auto *status = new QLabel;
        status->setObjectName("magicGenerationStatus");
        status->setTextFormat(Qt::PlainText);
        status->setWordWrap(true);
        layout->addRow(status);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Cancel);
        auto *generate = buttons->addButton(tr("Generate plan"), QDialogButtonBox::ActionRole);
        generate->setObjectName("generateMagicPlan");
        layout->addRow(buttons);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);

        QByteArray plan;
        std::unique_ptr<QTemporaryFile> input;
        QProcess generation;
        const auto refresh = [&] {
            const bool running = generation.state() != QProcess::NotRunning;
            const auto text = request->toPlainText().trimmed();
            generate->setEnabled(!running && !text.isEmpty() && text.size() <= 4000
                                 && !model->text().trimmed().isEmpty());
            model->setReadOnly(running);
            request->setReadOnly(running);
        };
        connect(&generation, &QProcess::stateChanged, &dialog, refresh);
        connect(request, &QPlainTextEdit::textChanged, &dialog, refresh);
        connect(model, &QLineEdit::textChanged, &dialog, refresh);
        refresh();

        connectJob(generation, [&](bool ok) {
            input.reset();
            if (!ok) {
                status->setText(backendError(generation));
                return;
            }
            plan = generation.readAllStandardOutput();
            if (!QJsonDocument::fromJson(plan).object().value("steps").isArray()) {
                status->setText(tr("The local model did not return an edit plan."));
                return;
            }
            settings.setValue("magic/ollamaModel", model->text().trimmed());
            dialog.accept();
        });
        connect(generate, &QPushButton::clicked, &dialog, [&] {
            const auto options = QJsonDocument(QJsonObject{
                {"request", request->toPlainText().trimmed()}, {"model", model->text().trimmed()},
                {"playhead", fps_ > 0 ? std::max(0, position_) / fps_ : 0},
                {"selection", timeline_->selectedClip()},
            }).toJson(QJsonDocument::Compact);
            input = std::make_unique<QTemporaryFile>(workspace_.filePath("magic-request-XXXXXX.json"));
            if (!input->open() || input->write(options) != options.size() || !input->flush()) {
                status->setText(tr("Could not prepare the edit request."));
                input.reset();
                return;
            }
            input->close();
            status->setText(tr("Generating an edit plan with the local model..."));
            run(generation, {room_, "--generate-magic-plan", input->fileName()});
        });
        const bool accepted = dialog.exec() == QDialog::Accepted;
        if (generation.state() != QProcess::NotRunning) {
            generation.kill();
            generation.waitForFinished(1000);
        }
        if (accepted) reviewMagicPlan(plan);
    }

    void reviewMagicPlan() {
        if (!magicPlanAction_->isEnabled()) return;
        const auto filename = QFileDialog::getOpenFileName(this, tr("Open edit plan"), {}, tr("Edit plans (*.json)"));
        if (filename.isEmpty()) return;
        QFile source(filename);
        if (!source.open(QIODevice::ReadOnly) || source.size() > 256 * 1024) {
            QMessageBox::warning(this, tr("Edit plan"), tr("Choose a readable edit plan of at most 256 KiB."));
            return;
        }
        reviewMagicPlan(source.read(256 * 1024 + 1));
    }

    void reviewMagicPlan(const QByteArray &data) {
        QTemporaryFile plan(workspace_.filePath("plan-XXXXXX.json"));
        if (data.size() > 256 * 1024 || !plan.open() || plan.write(data) != data.size() || !plan.flush()) {
            QMessageBox::warning(this, tr("Edit plan"), tr("Could not prepare the edit plan."));
            return;
        }
        plan.close();

        QDialog dialog(this);
        dialog.setWindowTitle(tr("Review edit plan"));
        dialog.resize(560, 415);
        auto *layout = new QVBoxLayout(&dialog);
        auto *summary = new QLabel(tr("Checking the edits..."));
        summary->setObjectName("magicPlanSummary");
        summary->setTextFormat(Qt::PlainText);
        summary->setWordWrap(true);
        layout->addWidget(summary);
        auto *edits = new QPlainTextEdit;
        edits->setObjectName("magicPlanSteps");
        edits->setReadOnly(true);
        layout->addWidget(edits, 1);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Cancel);
        auto *apply = buttons->addButton(tr("Apply plan"), QDialogButtonBox::AcceptRole);
        apply->setObjectName("applyMagicPlan");
        apply->setEnabled(false);
        layout->addWidget(buttons);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);

        QProcess verification;
        connectJob(verification, [&](bool ok) {
            const auto preview = QJsonDocument::fromJson(verification.readAllStandardOutput()).object();
            const auto steps = preview.value("steps").toArray();
            if (!ok || steps.isEmpty()) {
                summary->setText(backendError(verification));
                return;
            }
            int number = 0;
            for (const auto &raw : steps) {
                const auto step = raw.toObject();
                const auto operation = step.value("tool").toString().replace('_', ' ');
                const auto values = QJsonDocument(step.value("arguments").toObject()).toJson(QJsonDocument::Compact);
                edits->appendPlainText(tr("%1. %2\n%3").arg(++number).arg(operation, QString::fromUtf8(values)));
            }
            summary->setText(tr("Timeline length changes from %1 to %2 frames. You can undo the whole plan at once.")
                             .arg(preview.value("beforeFrames").toInt()).arg(preview.value("afterFrames").toInt()));
            apply->setEnabled(true);
        });
        run(verification, {room_, "--preview-magic-plan", plan.fileName()});
        const auto accepted = dialog.exec() == QDialog::Accepted && apply->isEnabled();
        if (verification.state() != QProcess::NotRunning) {
            verification.kill();
            verification.waitForFinished(1000);
        }
        if (!accepted) return;
        activePlanFile_ = plan.fileName();
        if (applyTimelineEdit({"--apply-magic-plan", activePlanFile_})) plan.setAutoRemove(false);
        else activePlanFile_.clear();
    }

    struct SceneSettingsFields {
        QLineEdit *interpreter;
        QLineEdit *model;
    };

    SceneSettingsFields addSceneSettings(QDialog &dialog, QFormLayout &form) {
        QSettings settings;
        auto *interpreter = new QLineEdit(settings.value("sceneSearch/python", python_).toString());
        interpreter->setObjectName("scenePython");
        auto *model = new QLineEdit(settings.value("sceneSearch/model").toString());
        model->setObjectName("sceneModel");
        auto *pythonButton = new QPushButton(tr("Browse..."));
        auto *pythonRow = new QHBoxLayout;
        pythonRow->addWidget(interpreter, 1);
        pythonRow->addWidget(pythonButton);
        form.addRow(tr("Python command"), pythonRow);
        connect(pythonButton, &QPushButton::clicked, &dialog, [this, window = &dialog, interpreter] {
            const auto file = QFileDialog::getOpenFileName(window, tr("Choose a Python executable"), interpreter->text());
            if (!file.isEmpty()) interpreter->setText(file);
        });
        auto *modelButton = new QPushButton(tr("Browse..."));
        auto *modelRow = new QHBoxLayout;
        modelRow->addWidget(model, 1);
        modelRow->addWidget(modelButton);
        form.addRow(tr("TinyCLIP model folder"), modelRow);
        connect(modelButton, &QPushButton::clicked, &dialog, [this, window = &dialog, model] {
            const auto folder = QFileDialog::getExistingDirectory(window, tr("Choose the TinyCLIP model folder"),
                                                                   model->text());
            if (!folder.isEmpty()) model->setText(folder);
        });
        return {interpreter, model};
    }

    void configureSceneIndex() {
        QSettings settings;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Background scene indexing"));
        auto *form = new QFormLayout(&dialog);
        auto *automatic = new QCheckBox(tr("Index pictures and video when Editroom is idle"));
        automatic->setObjectName("automaticSceneIndex");
        automatic->setChecked(settings.value("sceneSearch/automatic", false).toBool());
        form->addRow(automatic);
        const auto fields = addSceneSettings(dialog, *form);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        form->addRow(buttons);
        const auto refresh = [&] {
            buttons->button(QDialogButtonBox::Ok)->setEnabled(!automatic->isChecked()
                || (!fields.model->text().trimmed().isEmpty() && !fields.interpreter->text().trimmed().isEmpty()));
        };
        connect(automatic, &QCheckBox::toggled, &dialog, refresh);
        connect(fields.interpreter, &QLineEdit::textChanged, &dialog, refresh);
        connect(fields.model, &QLineEdit::textChanged, &dialog, refresh);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        dialog.resize(570, dialog.sizeHint().height());
        if (dialog.exec() != QDialog::Accepted) return;
        settings.setValue("sceneSearch/model", fields.model->text().trimmed());
        settings.setValue("sceneSearch/python", fields.interpreter->text().trimmed());
        settings.setValue("sceneSearch/automatic", automatic->isChecked());
        if (mediaIndexKind_ == MediaIndexKind::Scenes) mediaIndexFile_.reset();
        requestMediaIndex();
    }

    void findMedia(bool scenes) {
        if (!(scenes ? findSceneAction_ : findTranscriptAction_)->isEnabled()) return;
        pausePlayback(false);
        QDialog dialog(this);
        dialog.setWindowTitle(scenes ? tr("Find by picture content") : tr("Find in transcripts"));
        dialog.resize(660, 430);
        auto *layout = new QVBoxLayout(&dialog);
        QSettings settings;
        QLineEdit *model = nullptr;
        QLineEdit *interpreter = nullptr;
        if (scenes) {
            auto *config = new QFormLayout;
            const auto fields = addSceneSettings(dialog, *config);
            interpreter = fields.interpreter;
            model = fields.model;
            layout->addLayout(config);
        }

        auto *searchRow = new QHBoxLayout;
        auto *query = new QLineEdit;
        query->setObjectName(scenes ? "sceneQuery" : "transcriptQuery");
        const auto prompt = scenes ? tr("Describe a scene or object") : tr("Spoken word or phrase");
        query->setPlaceholderText(prompt);
        query->setAccessibleName(prompt);
        auto *submit = new QPushButton(tr("Search"));
        submit->setObjectName(scenes ? "runSceneSearch" : "runTranscriptSearch");
        searchRow->addWidget(query, 1);
        searchRow->addWidget(submit);
        layout->addLayout(searchRow);
        auto *hits = new QListWidget;
        hits->setObjectName(scenes ? "sceneMatches" : "transcriptMatches");
        hits->setAccessibleName(scenes ? tr("Scene matches") : tr("Transcript matches"));
        layout->addWidget(hits, 1);
        auto *status = new QLabel;
        status->setObjectName(scenes ? "sceneSearchStatus" : "transcriptSearchStatus");
        status->setWordWrap(true);
        layout->addWidget(status);

        auto *photo = scenes ? new Preview : nullptr;
        if (photo) {
            photo->setObjectName("sceneImagePreview");
            layout->addWidget(photo);
            photo->hide();
        }
        auto *video = new QVideoWidget;
        video->setMinimumHeight(155);
        layout->addWidget(video);
        video->hide();
        auto *player = new QMediaPlayer(&dialog);
        player->setObjectName("transcriptSourcePlayer");
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
        auto *output = new QAudioOutput(player);
        player->setAudioOutput(output);
#endif
        player->setVideoOutput(video);

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Close);
        auto *play = buttons->addButton(tr("Play source"), QDialogButtonBox::ActionRole);
        play->setObjectName(scenes ? "previewSceneSource" : "playTranscriptSource");
        auto *stop = buttons->addButton(tr("Stop"), QDialogButtonBox::ActionRole);
        stop->setEnabled(false);
        auto *jump = buttons->addButton(tr("Go to timeline"), QDialogButtonBox::ActionRole);
        jump->setObjectName(scenes ? "jumpToScene" : "jumpToTranscript");
        layout->addWidget(buttons);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);

        QProcess search;
        QUrl source;
        qint64 pending = -1;
        const auto selected = [&] {
            return hits->currentItem() ? hits->currentItem()->data(Qt::UserRole).toJsonObject() : QJsonObject{};
        };
        const auto refresh = [&] {
            const auto match = selected();
            const bool configured = !scenes || (!model->text().trimmed().isEmpty() && !interpreter->text().trimmed().isEmpty());
            submit->setEnabled(configured && !query->text().trimmed().isEmpty()
                               && search.state() == QProcess::NotRunning);
            play->setEnabled(!match.value("path").toString().isEmpty());
            play->setText(match.value("image").toBool() ? tr("Show source image") : tr("Play source"));
            jump->setEnabled(match.contains("frame"));
        };
        const auto cue = [&] {
            if (pending < 0) return;
            player->setPosition(std::exchange(pending, -1));
            player->play();
            stop->setEnabled(true);
        };
        connect(player, &QMediaPlayer::mediaStatusChanged, &dialog, [&](QMediaPlayer::MediaStatus state) {
            if (state == QMediaPlayer::LoadedMedia || state == QMediaPlayer::BufferedMedia) cue();
            if (state == QMediaPlayer::EndOfMedia) stop->setEnabled(false);
            if (state == QMediaPlayer::InvalidMedia) {
                status->setText(tr("Could not play the source media."));
                pending = -1;
                stop->setEnabled(false);
            }
        });
        connect(play, &QPushButton::clicked, &dialog, [&] {
            const auto match = selected();
            const auto filename = match.value("path").toString();
            if (photo && match.value("image").toBool()) {
                QPixmap picture(filename);
                photo->showFrame(picture, tr("Could not show the source image."));
                photo->show();
                return;
            }
            const auto candidate = QUrl::fromLocalFile(filename);
            pending = qRound64(match.value("start").toDouble() * 1000);
            video->setVisible(match.value("video").toBool());
            if (source == candidate && player->isSeekable()) {
                cue();
            } else {
                source = candidate;
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
                player->setSource(source);
#else
                player->setMedia(source);
#endif
            }
        });
        const auto stopSource = [&] {
            pending = -1;
            player->stop();
            stop->setEnabled(false);
        };
        connect(stop, &QPushButton::clicked, &dialog, stopSource);
        connect(jump, &QPushButton::clicked, &dialog, &QDialog::accept);
        connect(hits, &QListWidget::itemActivated, &dialog, [&](QListWidgetItem *) {
            if (jump->isEnabled()) jump->click();
            else if (play->isEnabled()) play->click();
        });
        connect(hits, &QListWidget::currentItemChanged, &dialog, [&] {
            stopSource();
            video->hide();
            if (photo) photo->hide();
            refresh();
        });

        const auto startSearch = [&] {
            if (!submit->isEnabled()) return;
            hits->clear();
            if (scenes) {
                const auto folder = model->text().trimmed();
                const auto executable = interpreter->text().trimmed();
                settings.setValue("sceneSearch/model", folder);
                settings.setValue("sceneSearch/python", executable);
                status->setText(tr("Searching pictures and video frames..."));
                run(search, {room_, "--find-scene=" + query->text().trimmed(), "--scene-model", folder,
                             "--ffmpeg", ffmpeg_}, executable);
            } else {
                status->setText(tr("Searching transcripts..."));
                QStringList arguments{room_, "--find-transcript=" + query->text().trimmed()};
                arguments << transcriptCacheArguments();
                run(search, arguments);
            }
            refresh();
        };
        submit->setDefault(true);
        connect(query, &QLineEdit::textChanged, &dialog, refresh);
        if (scenes) {
            connect(model, &QLineEdit::textChanged, &dialog, refresh);
            connect(interpreter, &QLineEdit::textChanged, &dialog, refresh);
        }
        connect(submit, &QPushButton::clicked, &dialog, startSearch);
        connectJob(search, [&](bool ok) {
            const auto results = QJsonDocument::fromJson(search.readAllStandardOutput()).object();
            if (!ok || !results.contains("matches")) {
                status->setText(backendError(search));
            } else {
                const auto entries = results.value("matches").toArray();
                for (const auto &entry : entries) {
                    const auto match = entry.toObject();
                    const auto name = match.value("name").toString();
                    const auto time = match.value("start").toDouble();
                    const auto title = match.value("image").toBool() ? name : tr("%1 · %2 s").arg(name).arg(time, 0, 'f', 3);
                    const auto text = scenes ? title : title + "\n" + match.value("excerpt").toString();
                    auto *row = new QListWidgetItem(text, hits);
                    row->setData(Qt::UserRole, match);
                }
                if (entries.isEmpty()) {
                    const bool indexed = results.value("indexed").toInt() > 0;
                    if (scenes)
                        status->setText(indexed ? tr("No matching scenes.") : tr("No available pictures or videos."));
                    else
                        status->setText(indexed ? tr("No matching words.") : tr("No media in this project has a transcript."));
                } else {
                    status->setText(results.value("truncated").toBool() ? tr("Showing the first %1 matches.").arg(entries.size())
                                                                       : tr("%n match(es)", nullptr, entries.size()));
                    hits->setCurrentRow(0);
                }
                const auto skipped = results.value("skipped").toInt();
                if (scenes && skipped)
                    status->setText(status->text() + "\n" + tr("%n source(s) could not be read.", nullptr, skipped));
            }
            refresh();
        });
        refresh();
        query->setFocus();
        const auto result = dialog.exec();
        if (search.state() != QProcess::NotRunning) {
            search.kill();
            search.waitForFinished(1000);
        }
        player->stop();
        if (result != QDialog::Accepted) return;
        const auto match = selected();
        if (!match.contains("frame")) return;
        for (int row = 0; row < mediaList_->count(); ++row) {
            auto *item = mediaList_->item(row);
            if (item->data(AssetIdRole).toString() == match.value("asset").toString()) {
                mediaList_->setCurrentItem(item);
                break;
            }
        }
        timeline_->selectClip(match.value("clip").toString());
        seek(match.value("frame").toInt());
    }

    const CaptionCue *captionAtPlayhead() const {
        const auto after = std::upper_bound(captionCues_.begin(), captionCues_.end(), position_,
                                            [](int frame, const auto &cue) { return frame < cue.start; });
        if (after == captionCues_.begin()) return nullptr;
        const auto &cue = *(after - 1);
        return position_ < cue.end ? &cue : nullptr;
    }

    void editCaptionText() {
        const auto *active = captionAtPlayhead();
        if (!editCaptionAction_->isEnabled() || !active) return;
        const auto cue = *active;
        bool accepted = false;
        const auto text = QInputDialog::getMultiLineText(this, tr("Edit caption"), tr("Caption text"),
                                                         cue.text, &accepted);
        if (!accepted || text == cue.text) return;
        const QJsonObject change{{"id", cue.id}, {"text", text}};
        const auto json = QString::fromUtf8(QJsonDocument(change).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--caption-text", json});
    }

    void setCaptionStyle() {
        if (!captionStyleAction_->isEnabled()) return;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Caption style"));
        auto *layout = new QFormLayout(&dialog);
        auto *size = new QDoubleSpinBox;
        size->setObjectName("captionStyleSize");
        size->setRange(28, 140);
        size->setValue(captionStyle_.value("size").toDouble(64));
        layout->addRow(tr("Text size"), size);
        auto *y = new QDoubleSpinBox;
        y->setObjectName("captionStyleY");
        y->setRange(0, 100);
        y->setSuffix("%");
        y->setValue(captionStyle_.value("y").toDouble(0.78) * 100);
        layout->addRow(tr("Vertical position"), y);
        auto *highlight = new QCheckBox(tr("Highlight the current word"));
        highlight->setObjectName("captionStyleHighlight");
        highlight->setChecked(captionStyle_.value("highlight").toBool(true));
        layout->addRow(highlight);

        QColor text = Qt::white;
        QColor highlighted = QColor::fromRgbF(1, 0.84, 0.25);
        QColor edge = Qt::black;
        const auto addColor = [&](const QString &key, const QString &label, QColor &color) {
            const auto saved = captionStyle_.value(key).toObject();
            if (!saved.isEmpty())
                color = QColor::fromRgbF(saved.value("r").toDouble(), saved.value("g").toDouble(),
                                         saved.value("b").toDouble(), saved.value("a").toDouble(1));
            auto *button = new QPushButton(color.name());
            button->setObjectName(QStringLiteral("captionStyle-") + key);
            connect(button, &QPushButton::clicked, &dialog, [&dialog, button, &color, label] {
                const auto selected = QColorDialog::getColor(color, &dialog, label, QColorDialog::ShowAlphaChannel);
                if (!selected.isValid()) return;
                color = selected;
                button->setText(color.name());
            });
            layout->addRow(label, button);
            return button;
        };
        auto *textButton = addColor("textColor", tr("Text color"), text);
        auto *highlightButton = addColor("highlightColor", tr("Highlight color"), highlighted);
        connect(highlight, &QCheckBox::toggled, highlightButton, &QPushButton::setEnabled);
        highlightButton->setEnabled(highlight->isChecked());

        auto *outline = new QCheckBox(tr("Draw text outline"));
        outline->setObjectName("captionStyleOutline");
        outline->setChecked(captionStyle_.value("outline").toBool(true));
        layout->addRow(outline);
        auto *outlineButton = addColor("outlineColor", tr("Outline color"), edge);
        connect(outline, &QCheckBox::toggled, outlineButton, &QPushButton::setEnabled);
        outlineButton->setEnabled(outline->isChecked());

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [&] {
            size->setValue(64);
            y->setValue(78);
            highlight->setChecked(true);
            outline->setChecked(true);
            text = Qt::white;
            highlighted = QColor::fromRgbF(1, 0.84, 0.25);
            edge = Qt::black;
            textButton->setText(text.name());
            highlightButton->setText(highlighted.name());
            outlineButton->setText(edge.name());
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;

        const auto components = [](const QColor &color) {
            return QJsonObject{{"r", color.redF()}, {"g", color.greenF()}, {"b", color.blueF()}, {"a", color.alphaF()}};
        };
        const QJsonObject style{{"size", size->value()}, {"y", y->value() / 100},
                                {"highlight", highlight->isChecked()}, {"outline", outline->isChecked()},
                                {"textColor", components(text)}, {"highlightColor", components(highlighted)},
                                {"outlineColor", components(edge)}};
        const auto json = QString::fromUtf8(QJsonDocument(style).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--caption-style", json});
    }

    void setClipSpeedRamp() {
        const auto *clip = selectedSourceClip();
        if (!clip || !speedRampAction_->isEnabled()) return;
        const auto id = clip->id;
        const auto effect = clip->ramp;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Speed ramp"));
        auto *layout = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable speed ramp"));
        enabled->setObjectName("speedRampEnabled");
        enabled->setChecked(true);
        layout->addRow(enabled);
        layout->addRow(tr("Source range"),
                       new QLabel(tr("%1–%2 s").arg(clip->sourceStart, 0, 'f', 3).arg(clip->sourceEnd, 0, 'f', 3)));
        const auto range = clip->sourceEnd - clip->sourceStart;
        const QStringList keys{"inFrom", "inTo", "outFrom", "outTo", "startSpeed", "endSpeed"};
        const QStringList labels{tr("Ease-in starts"), tr("Ease-in ends"), tr("Ease-out starts"),
                                 tr("Ease-out ends"), tr("Starting speed"), tr("Ending speed")};
        const std::vector<double> defaults{clip->sourceStart + range * 0.1, clip->sourceStart + range * 0.3,
                                           clip->sourceEnd - range * 0.3, clip->sourceEnd - range * 0.1,
                                           clip->speed, clip->speed};
        std::vector<QDoubleSpinBox *> inputs;
        for (int index = 0; index < keys.size(); ++index) {
            auto *input = new QDoubleSpinBox;
            input->setObjectName(QStringLiteral("speedRamp-") + keys[index]);
            const bool time = index < 4;
            input->setDecimals(time ? 3 : 2);
            input->setRange(time ? -864000 : 5, time ? 864000 : 10000);
            input->setSuffix(time ? tr(" s") : tr("%"));
            input->setSingleStep(time ? 0.05 : 5);
            input->setValue(effect.value(keys[index]).toDouble(defaults[index]) * (time ? 1 : 100));
            inputs.push_back(input);
            layout->addRow(labels[index], input);
        }

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        const auto refresh = [&] {
            const bool active = enabled->isChecked();
            for (auto *input : inputs) input->setEnabled(active);
            const bool ordered = std::is_sorted(inputs.begin(), inputs.begin() + 4,
                                                 [](auto *a, auto *b) { return a->value() < b->value(); });
            buttons->button(QDialogButtonBox::Ok)->setEnabled(!active || ordered);
        };
        connect(enabled, &QCheckBox::toggled, &dialog, refresh);
        for (auto *input : inputs)
            connect(input, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, refresh);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [&] {
            for (int index = 0; index < keys.size(); ++index)
                inputs[index]->setValue(defaults[index] * (index < 4 ? 1 : 100));
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        if (dialog.exec() != QDialog::Accepted) return;
        QString json = "null";
        if (enabled->isChecked()) {
            QJsonObject ramp;
            for (int index = 0; index < keys.size(); ++index)
                ramp[keys[index]] = inputs[index]->value() / (index < 4 ? 1 : 100);
            json = QString::fromUtf8(QJsonDocument(ramp).toJson(QJsonDocument::Compact));
        }
        applySpeedEdit("--speed-ramp", json, id);
    }

    void setClipSpeed() {
        const auto *clip = selectedSourceClip();
        if (!clip || !speedAction_->isEnabled()) return;
        const auto id = clip->id;
        const auto oldPercent = clip->speed * 100;
        bool ok = false;
        const auto percent = QInputDialog::getDouble(this, tr("Clip speed"), tr("Playback speed (%)"),
                                                    oldPercent, 5, 10000, 2, &ok);
        if (ok && std::abs(oldPercent - percent) >= 0.005)
            applySpeedEdit("--clip-speed", QString::number(percent / 100, 'g', 12), id);
    }

    void applySpeedEdit(const QString &option, const QString &value, const QString &id) {
        QStringList edit{option, value, "--selected-clip", id};
        if (stickyEdgesAction_->isChecked()) edit << "--sticky-edges";
        applyTimelineEdit(edit);
    }

    void setClipFraming() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!framingAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto existing = clip->framing;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Clip framing"));
        auto *layout = new QFormLayout(&dialog);

        auto *scale = new QDoubleSpinBox;
        scale->setObjectName("framingScale");
        scale->setSuffix("%");
        scale->setDecimals(1);
        scale->setRange(5, 1000);
        scale->setValue(existing.value("scale").toDouble(1) * 100);
        layout->addRow(tr("Scale"), scale);
        auto *x = new QDoubleSpinBox;
        auto *y = new QDoubleSpinBox;
        x->setObjectName("framingX");
        y->setObjectName("framingY");
        x->setSuffix(tr(" px"));
        y->setSuffix(tr(" px"));
        x->setDecimals(1);
        y->setDecimals(1);
        const auto bounds = [=](double percent) {
            const auto factor = percent / 100;
            const auto reach = factor > 1.001 ? (factor - 1) / 2 : (1 + factor) / 2;
            const auto horizontal = reach * frameSize_.width(), vertical = reach * frameSize_.height();
            x->setRange(-horizontal, horizontal);
            y->setRange(-vertical, vertical);
        };
        bounds(scale->value());
        x->setValue(existing.value("x").toDouble() * frameSize_.width());
        y->setValue(existing.value("y").toDouble() * frameSize_.height());
        connect(scale, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, bounds);
        layout->addRow(tr("Horizontal position"), x);
        layout->addRow(tr("Vertical position"), y);

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel | QDialogButtonBox::Reset);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [=] {
            scale->setValue(100);
            x->setValue(0);
            y->setValue(0);
        });
        layout->addRow(buttons);
        if (dialog.exec() != QDialog::Accepted) return;
        applyTimelineEdit({"--clip-framing", QString::number(scale->value() / 100, 'g', 12),
                           QString::number(x->value() / frameSize_.width(), 'g', 12),
                           QString::number(y->value() / frameSize_.height(), 'g', 12),
                           "--selected-clip", id});
    }

    void setClipMotion(const QString &axis = {}) {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!framingAction_->isEnabled() || !clip) return;
        const bool zoom = axis.isEmpty();
        const auto id = clip->id;
        const auto duration = clip->duration;
        const auto key = zoom ? QStringLiteral("zoom") : axis + "Move";
        const auto current = clip->framing.value(key).toObject();
        QDialog dialog(this);
        dialog.setWindowTitle(zoom ? tr("Clip zoom") : axis == "x" ? tr("Horizontal motion") : tr("Vertical motion"));
        auto *layout = new QFormLayout(&dialog);

        auto *mode = new QComboBox;
        mode->setObjectName(zoom ? "zoomMode" : "axisMotionMode");
        mode->addItem(tr("None"), QString{});
        mode->addItem(zoom ? tr("Zoom in") : tr("Move to target"), "in");
        mode->addItem(zoom ? tr("Zoom out") : tr("Move from target"), "out");
        mode->addItem(zoom ? tr("Zoom in and out") : tr("Move to target and back"), "inOut");
        mode->setCurrentIndex(std::max(0, mode->findData(current.value("mode").toString())));
        layout->addRow(tr("Animation"), mode);

        auto *start = new QDoubleSpinBox;
        start->setObjectName(zoom ? "zoomStartScale" : "motionStartPosition");
        start->setDecimals(1);
        const double units = zoom ? 100 : axis == "x" ? frameSize_.width() : frameSize_.height();
        const double before = current.value("from").toDouble(zoom ? 1 : 0) * units;
        if (zoom) {
            start->setRange(5, 1000);
            start->setSuffix("%");
        } else {
            const auto targetScale = clip->framing.value("scale").toDouble(1);
            const auto reach = (targetScale + 1) / 2 * units;
            start->setRange(std::min(-reach, before), std::max(reach, before));
            start->setSuffix(tr(" px"));
        }
        start->setValue(before);
        layout->addRow(zoom ? tr("Starting scale") : tr("Starting position"), start);

        const auto length = std::min(std::clamp(duration / 4, 0.5, 2.0), duration / 2);
        const auto addTime = [&](const QString &label, const char *key, double fallback) {
            auto *field = new QDoubleSpinBox;
            field->setObjectName(QStringLiteral("zoom") + QString::fromLatin1(key));
            field->setDecimals(6);
            field->setSingleStep(1 / fps_);
            field->setRange(0, duration);
            field->setSuffix(tr(" s"));
            field->setValue(current.value(QLatin1String(key)).toDouble(fallback));
            layout->addRow(label, field);
            return field;
        };
        auto *p1 = addTime(tr("Move in starts at"), "p1", 0);
        auto *p2 = addTime(tr("Move in ends at"), "p2", length);
        auto *p3 = addTime(tr("Move out starts at"), "p3", duration - length);
        auto *p4 = addTime(tr("Move out ends at"), "p4", duration);
        auto *smooth = new QCheckBox(tr("Ease in and out"));
        smooth->setObjectName("zoomSmooth");
        smooth->setChecked(current.value("smooth").toBool(true));
        layout->addRow(smooth);
        auto *error = new QLabel(tr("Animation times must be in order."));
        layout->addRow(error);

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        layout->addRow(buttons);
        const auto refresh = [=] {
            const auto chosen = mode->currentData().toString();
            const bool enabled = !chosen.isEmpty();
            const bool in = enabled && chosen != "out";
            const bool out = enabled && chosen != "in";
            start->setEnabled(enabled);
            smooth->setEnabled(enabled);
            p1->setEnabled(in);
            p2->setEnabled(in);
            p3->setEnabled(out);
            p4->setEnabled(out);
            const bool valid = (!in || p1->value() <= p2->value())
                && (!out || p3->value() <= p4->value()) && (!(in && out) || p2->value() <= p3->value());
            error->setVisible(!valid);
            buttons->button(QDialogButtonBox::Ok)->setEnabled(valid);
        };
        connect(mode, QOverload<int>::of(&QComboBox::currentIndexChanged), &dialog, refresh);
        for (auto *field : {p1, p2, p3, p4})
            connect(field, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, refresh);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        if (dialog.exec() != QDialog::Accepted) return;
        const auto chosen = mode->currentData().toString();
        if (chosen.isEmpty() && current.isEmpty()) return;
        const QJsonObject motion{{"mode", chosen}, {"from", start->value() / units},
                               {"p1", chosen == "out" ? 0 : p1->value()},
                               {"p2", chosen == "out" ? 0 : p2->value()},
                               {"p3", chosen == "in" ? duration : p3->value()},
                               {"p4", chosen == "in" ? duration : p4->value()}, {"smooth", smooth->isChecked()}};
        const auto json = chosen.isEmpty() ? QStringLiteral("null")
            : QString::fromUtf8(QJsonDocument(motion).toJson(QJsonDocument::Compact));
        QStringList arguments = zoom ? QStringList{"--clip-zoom"} : QStringList{"--clip-axis", axis};
        arguments << json << "--selected-clip" << id;
        applyTimelineEdit(arguments);
    }

    void setClipTransition() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!transitionAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto transition = clip->transition;
        const bool canTransition = clip->canTransition;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Incoming transition"));
        auto *layout = new QFormLayout(&dialog);
        auto *kind = new QComboBox;
        kind->setObjectName("clipTransitionKind");
        kind->addItem(tr("None"), "none");
        kind->addItem(tr("Dip to black"), "dipToBlack");
        kind->addItem(tr("Dissolve"), "dissolve");
        kind->addItem(tr("Wipe"), "wipe");
        kind->setCurrentIndex(std::max(0, kind->findData(transition.value("kind").toString())));
        layout->addRow(tr("Transition"), kind);
        auto *duration = new QDoubleSpinBox;
        duration->setObjectName("clipTransitionDuration");
        duration->setDecimals(3);
        duration->setSuffix(tr(" s"));
        const auto initial = transition.value("duration").toDouble(0.5);
        duration->setRange(0.001, std::max({10.0, initial, clip->duration * 2}));
        duration->setSingleStep(1 / fps_);
        duration->setValue(initial);
        layout->addRow(tr("Duration"), duration);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        layout->addRow(buttons);
        const auto refresh = [=] {
            const bool enabled = kind->currentData().toString() != "none";
            duration->setEnabled(enabled);
            buttons->button(QDialogButtonBox::Ok)->setEnabled(!enabled || canTransition);
        };
        connect(kind, QOverload<int>::of(&QComboBox::currentIndexChanged), &dialog, refresh);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        if (dialog.exec() != QDialog::Accepted) return;
        const auto chosen = kind->currentData().toString();
        if (chosen == "none" && transition.isEmpty()) return;
        applyTimelineEdit({"--clip-transition", chosen, QString::number(duration->value(), 'g', 12),
                           "--selected-clip", id});
    }

    void setClipGrade() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!gradeAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto existing = clip->grade;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Color grade"));
        auto *layout = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable color grade"));
        enabled->setObjectName("gradeEnabled");
        enabled->setChecked(!existing.value("off").toBool());
        layout->addRow(enabled);
        auto *look = new QComboBox;
        look->setObjectName("gradeLook");
        look->addItem(tr("None"), QString{});
        for (const auto &preset : builtInLooks()) look->addItem(preset.first, preset.second);
        const auto activeLook = existing.value("look").toString();
        if (!activeLook.isEmpty() && look->findData(activeLook) < 0)
            look->addItem(QFileInfo(activeLook).completeBaseName(), activeLook);
        look->setCurrentIndex(std::max(0, look->findData(activeLook)));
        auto *lookRow = new QHBoxLayout;
        lookRow->addWidget(look, 1);
        auto *browse = new QPushButton(tr("Load LUT…"));
        browse->setObjectName("loadGradeLut");
        lookRow->addWidget(browse);
        layout->addRow(tr("Look"), lookRow);
        connect(browse, &QPushButton::clicked, &dialog, [&dialog, look] {
            const auto filename = QFileDialog::getOpenFileName(&dialog, tr("Load color lookup table"), {},
                                                                tr("3D lookup tables (*.cube)"));
            if (filename.isEmpty()) return;
            const auto index = look->findData(filename);
            if (index < 0) look->addItem(QFileInfo(filename).completeBaseName(), filename);
            look->setCurrentIndex(index < 0 ? look->count() - 1 : index);
        });
        auto *intensity = new QDoubleSpinBox;
        intensity->setObjectName("gradeLookIntensity");
        intensity->setDecimals(1);
        intensity->setRange(0, 100);
        intensity->setSuffix("%");
        intensity->setValue(100 * existing.value("lookIntensity").toDouble(1));
        const auto refreshLook = [=] { intensity->setEnabled(!look->currentData().toString().isEmpty()); };
        connect(look, QOverload<int>::of(&QComboBox::currentIndexChanged), &dialog, refreshLook);
        refreshLook();
        layout->addRow(tr("Look intensity"), intensity);

        std::vector<std::pair<QString, QDoubleSpinBox *>> numbers;
        const auto valueField = [&](const QString &key, double limit, int decimals = 1) {
            auto *field = new QDoubleSpinBox;
            field->setObjectName(QStringLiteral("grade-") + key);
            field->setDecimals(decimals);
            field->setRange(-limit, limit);
            field->setValue(existing.value(key).toDouble());
            numbers.emplace_back(key, field);
            return field;
        };
        layout->addRow(tr("Exposure (stops)"), valueField("exposure", 2, 2));
        layout->addRow(tr("Contrast"), valueField("contrast", 50));
        layout->addRow(tr("Saturation"), valueField("saturation", 100));
        layout->addRow(tr("Temperature"), valueField("temperature", 50));
        layout->addRow(tr("Tint"), valueField("tint", 50));

        QJsonObject values;
        std::vector<std::pair<QString, QPushButton *>> wheels;
        constexpr double fullTurn = 6.283185307179586;
        const auto paintTint = [](QPushButton *button, const QColor &color) {
            QPixmap swatch(16, 16);
            swatch.fill(color);
            button->setIcon(QIcon(swatch));
        };
        const auto tintColor = [](const QJsonObject &point) {
            const auto x = point.value("x").toDouble(), y = point.value("y").toDouble();
            double hue = std::atan2(y, x) / fullTurn;
            if (hue < 0) hue += 1;
            return QColor::fromHsvF(hue, std::min(1.0, std::hypot(x, y)), 1);
        };
        const auto addWheel = [&](const QString &label, const QString &key) {
            auto point = existing.value(key).toObject();
            point["x"] = point.value("x").toDouble();
            point["y"] = point.value("y").toDouble();
            values.insert(key, point);
            auto *row = new QHBoxLayout;
            auto *tint = new QPushButton(tr("Color…"));
            tint->setObjectName(QStringLiteral("grade-") + key);
            paintTint(tint, tintColor(point));
            wheels.emplace_back(key, tint);
            connect(tint, &QPushButton::clicked, &dialog, [&, key, label, tint] {
                const auto color = QColorDialog::getColor(tintColor(values.value(key).toObject()), &dialog, label);
                if (!color.isValid()) return;
                const double radius = color.hsvSaturationF();
                const double angle = std::max(0.0, double(color.hsvHueF())) * fullTurn;
                values[key] = QJsonObject{{"x", radius * std::cos(angle)}, {"y", radius * std::sin(angle)}};
                paintTint(tint, color);
            });
            row->addWidget(tint);
            auto *level = valueField(key + "Level", 100);
            level->setAccessibleName(tr("%1 level").arg(label));
            row->addWidget(level);
            layout->addRow(label, row);
        };
        addWheel(tr("Shadows"), "shadows");
        addWheel(tr("Midtones"), "midtones");
        addWheel(tr("Highlights"), "highlights");

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [&] {
            look->setCurrentIndex(0);
            intensity->setValue(100);
            for (const auto &field : numbers) field.second->setValue(0);
            for (const auto &wheel : wheels) {
                values[wheel.first] = QJsonObject{{"x", 0}, {"y", 0}};
                paintTint(wheel.second, Qt::white);
            }
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;
        values["off"] = !enabled->isChecked();
        const auto lookName = look->currentData().toString();
        values["look"] = lookName.isEmpty() ? QJsonValue(QJsonValue::Null) : QJsonValue(lookName);
        values["lookIntensity"] = intensity->value() / 100;
        for (const auto &field : numbers) values[field.first] = field.second->value();
        const auto json = QString::fromUtf8(QJsonDocument(values).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--clip-grade", json, "--selected-clip", id});
    }

    void setClipHueSaturation() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!hueSaturationAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto existing = clip->hueSaturation;
        const auto shifts = existing.value("shifts").toObject();

        QDialog dialog(this);
        dialog.setWindowTitle(tr("Hue/Saturation"));
        auto *layout = new QVBoxLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable Hue/Saturation"));
        enabled->setObjectName("hueSaturationEnabled");
        enabled->setChecked(existing.value("on").toBool(true));
        layout->addWidget(enabled);
        auto *fields = new QGridLayout;
        layout->addLayout(fields);
        const QStringList keys{"hue", "saturation", "lightness"};
        const QStringList labels{tr("Hue"), tr("Saturation"), tr("Lightness")};
        const QStringList ranges{"master", "reds", "yellows", "greens", "cyans", "blues", "magentas"};
        const QStringList names{tr("Master"), tr("Reds"), tr("Yellows"), tr("Greens"), tr("Cyans"),
                                tr("Blues"), tr("Magentas")};
        std::vector<std::vector<QDoubleSpinBox *>> inputs;
        for (int column = 0; column < keys.size(); ++column)
            fields->addWidget(new QLabel(labels[column]), 0, column + 1);
        for (int row = 0; row < ranges.size(); ++row) {
            fields->addWidget(new QLabel(names[row]), row + 1, 0);
            const auto shift = shifts.value(ranges[row]).toObject();
            auto &controls = inputs.emplace_back();
            for (int column = 0; column < keys.size(); ++column) {
                auto *field = new QDoubleSpinBox;
                const auto limit = column == 0 ? 180 : 100;
                field->setRange(-limit, limit);
                field->setDecimals(1);
                field->setSuffix(column == 0 ? tr("°") : tr("%"));
                field->setValue(shift.value(keys[column]).toDouble());
                field->setAccessibleName(tr("%1 %2").arg(names[row], labels[column]));
                field->setObjectName(QStringLiteral("hueSaturation-") + ranges[row] + "-" + keys[column]);
                fields->addWidget(field, row + 1, column + 1);
                controls.push_back(field);
            }
        }
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addWidget(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [&] {
            for (const auto &row : inputs)
                for (auto *field : row) field->setValue(0);
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;

        QJsonObject values;
        for (int row = 0; row < ranges.size(); ++row) {
            QJsonObject shift;
            bool adjusted = false;
            for (int column = 0; column < keys.size(); ++column) {
                const auto value = inputs[row][column]->value();
                shift[keys[column]] = value;
                adjusted = adjusted || value != 0;
            }
            if (adjusted) values[ranges[row]] = shift;
        }
        const QJsonObject effect{{"on", enabled->isChecked()}, {"shifts", values}};
        const auto json = QString::fromUtf8(QJsonDocument(effect).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--clip-hue-saturation", json, "--selected-clip", id});
    }

    void setClipLevels() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!levelsAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto existing = clip->levels;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Levels"));
        auto *layout = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable levels"));
        enabled->setObjectName("levelsEnabled");
        enabled->setChecked(existing.value("on").toBool(true));
        layout->addRow(enabled);

        auto *black = new QDoubleSpinBox;
        black->setObjectName("levelsBlack");
        black->setRange(0, 254);
        black->setValue(existing.value("black").toDouble(0));
        layout->addRow(tr("Black point"), black);
        auto *white = new QDoubleSpinBox;
        white->setObjectName("levelsWhite");
        white->setRange(1, 255);
        white->setValue(existing.value("white").toDouble(255));
        auto *gamma = new QDoubleSpinBox;
        gamma->setObjectName("levelsGamma");
        gamma->setRange(0.01, 9.99);
        gamma->setSingleStep(0.05);
        gamma->setValue(existing.value("midtones").toDouble(1));
        layout->addRow(tr("Midtone gamma"), gamma);
        layout->addRow(tr("White point"), white);
        const auto updateBounds = [=] {
            black->setMaximum(white->value() - 1);
            white->setMinimum(black->value() + 1);
        };
        connect(black, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, updateBounds);
        connect(white, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, updateBounds);
        updateBounds();

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [=] {
            black->setValue(0);
            white->setValue(255);
            gamma->setValue(1);
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;

        const QJsonObject effect{{"on", enabled->isChecked()}, {"black", black->value()}, {"white", white->value()},
                                 {"midtones", gamma->value() == 1 ? QJsonValue(QJsonValue::Null)
                                                                 : QJsonValue(gamma->value())}};
        const auto json = QString::fromUtf8(QJsonDocument(effect).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--clip-levels", json, "--selected-clip", id});
    }

    void setClipGreenScreen() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!greenScreenAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto existing = clip->greenScreen;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Green screen"));
        auto *layout = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable screen key"));
        enabled->setObjectName("greenScreenEnabled");
        enabled->setChecked(existing.value("on").toBool(true));
        layout->addRow(enabled);
        auto *screen = new QComboBox;
        screen->setObjectName("greenScreenColor");
        screen->addItems({tr("Green"), tr("Blue")});
        screen->setCurrentIndex(existing.value("blue").toBool() ? 1 : 0);
        layout->addRow(tr("Screen color"), screen);

        auto *threshold = new QDoubleSpinBox;
        threshold->setObjectName("greenScreenThreshold");
        threshold->setRange(0, 100);
        threshold->setSuffix("%");
        threshold->setValue(existing.value("threshold").toDouble(40));
        layout->addRow(tr("Threshold"), threshold);
        auto *feather = new QDoubleSpinBox;
        feather->setObjectName("greenScreenFeather");
        feather->setRange(0, 100);
        feather->setSuffix("%");
        feather->setValue(existing.value("feather").toDouble(10));
        layout->addRow(tr("Feather"), feather);

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [=] {
            screen->setCurrentIndex(0);
            threshold->setValue(40);
            feather->setValue(10);
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;

        const QJsonObject effect{{"on", enabled->isChecked()}, {"blue", screen->currentIndex() == 1},
                                 {"threshold", threshold->value()}, {"feather", feather->value()}};
        const auto json = QString::fromUtf8(QJsonDocument(effect).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--clip-green-screen", json, "--selected-clip", id});
    }

    void setClipMask() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!maskAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        auto effect = clip->mask;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Mask"));
        auto *layout = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable mask"));
        enabled->setObjectName("maskEnabled");
        enabled->setChecked(effect.value("on").toBool(true));
        layout->addRow(enabled);
        auto *region = new QComboBox;
        region->setObjectName("maskRegion");
        region->addItems({tr("Inside the mask"), tr("Outside the mask")});
        region->setCurrentIndex(effect.value("keepOutside").toBool() ? 1 : 0);
        layout->addRow(tr("Keep"), region);

        struct MaskField {
            const char *key;
            QString label;
            double value, minimum, maximum, displayScale;
            QString suffix;
        };
        const std::vector<MaskField> fields{
            {"x", tr("Center X"), 0.5, -1000, 1000, 100, tr("%")},
            {"y", tr("Center Y"), 0.5, -1000, 1000, 100, tr("%")},
            {"width", tr("Width"), 0.6, 0.01, 2000, 100, tr("%")},
            {"height", tr("Height"), 0.6, 0.01, 2000, 100, tr("%")},
            {"rotation", tr("Rotation"), 0, -360, 360, 1, tr("°")},
            {"corners", tr("Corners"), 0, 0, 100, 1, tr("%")},
            {"feather", tr("Feather"), 0, 0, 200, 1, {}},
            {"shadow", tr("Shadow"), 0, 0, 100, 1, tr("%")}};
        std::vector<QDoubleSpinBox *> inputs;
        for (const auto &field : fields) {
            auto *input = new QDoubleSpinBox;
            input->setObjectName(QStringLiteral("mask-") + field.key);
            input->setRange(field.minimum, field.maximum);
            input->setSuffix(field.suffix);
            input->setValue(effect.value(field.key).toDouble(field.value) * field.displayScale);
            inputs.push_back(input);
            layout->addRow(field.label, input);
        }
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [&] {
            region->setCurrentIndex(0);
            for (size_t index = 0; index < fields.size(); ++index)
                inputs[index]->setValue(fields[index].value * fields[index].displayScale);
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;

        effect["on"] = enabled->isChecked();
        effect["keepOutside"] = region->currentIndex() == 1;
        for (size_t index = 0; index < fields.size(); ++index)
            effect[fields[index].key] = inputs[index]->value() / fields[index].displayScale;
        const auto json = QString::fromUtf8(QJsonDocument(effect).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--clip-mask", json, "--selected-clip", id});
    }

    void setClipDropShadow() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!dropShadowAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        auto effect = clip->dropShadow;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Drop shadow"));
        auto *layout = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Enable drop shadow"));
        enabled->setObjectName("dropShadowEnabled");
        enabled->setChecked(effect.value("on").toBool(true));
        layout->addRow(enabled);

        const auto savedColor = effect.value("color").toObject();
        QColor color = QColor::fromRgbF(savedColor.value("r").toDouble(), savedColor.value("g").toDouble(),
                                        savedColor.value("b").toDouble());
        auto *picker = new QPushButton(color.name());
        picker->setObjectName("dropShadowColor");
        layout->addRow(tr("Color"), picker);
        connect(picker, &QPushButton::clicked, &dialog, [&] {
            const auto selected = QColorDialog::getColor(color, &dialog, tr("Drop shadow color"));
            if (!selected.isValid()) return;
            color = selected;
            picker->setText(color.name());
        });

        const auto field = [&](const QString &key, const QString &label, double initial, double maximum,
                               const QString &suffix = {}) {
            auto *input = new QDoubleSpinBox;
            input->setObjectName(QStringLiteral("dropShadow-") + key);
            input->setRange(0, maximum);
            input->setSuffix(suffix);
            input->setValue(initial);
            layout->addRow(label, input);
            return input;
        };
        auto *opacity = field("opacity", tr("Opacity"), 100 * effect.value("opacity").toDouble(0.6), 100, tr("%"));
        auto *blur = field("blur", tr("Blur"), effect.value("blur").toDouble(14), 120);
        auto *distance = field("distance", tr("Distance"), effect.value("distance").toDouble(5), 120);

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel
                                             | QDialogButtonBox::Reset);
        layout->addRow(buttons);
        connect(buttons->button(QDialogButtonBox::Reset), &QPushButton::clicked, &dialog, [&] {
            color = Qt::black;
            picker->setText(color.name());
            opacity->setValue(60);
            blur->setValue(14);
            distance->setValue(5);
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;

        effect["on"] = enabled->isChecked();
        effect["color"] = QJsonObject{{"r", color.redF()}, {"g", color.greenF()}, {"b", color.blueF()}, {"a", 1}};
        effect["opacity"] = opacity->value() / 100;
        effect["blur"] = blur->value();
        effect["distance"] = distance->value();
        const auto json = QString::fromUtf8(QJsonDocument(effect).toJson(QJsonDocument::Compact));
        applyTimelineEdit({"--clip-drop-shadow", json, "--selected-clip", id});
    }

    const TimelineClip *editableVoiceClip() const {
        auto *selected = timeline_->selectedClipOfKind(false);
        if (selected) return selected->offline ? nullptr : selected;
        const auto *picture = timeline_->selectedClipOfKind(true);
        if (!picture || picture->linkId.isEmpty()) return nullptr;
        for (const auto &track : timeline_->tracks()) {
            if (track.video || track.locked) continue;
            for (const auto &clip : track.clips) {
                if (clip.linkId.compare(picture->linkId, Qt::CaseInsensitive) != 0) continue;
                if (selected) return nullptr;
                selected = &clip;
            }
        }
        return selected && !selected->offline ? selected : nullptr;
    }

    void setVoiceIsolation() {
        if (!voiceIsolationAction_->isEnabled()) return;
        const auto *sound = editableVoiceClip();
        if (!sound) return;
        const auto id = timeline_->selectedClip();
        const auto current = sound->voiceIsolation;
        const bool ready = sound->voiceIsolationReady;
        QSettings preferences;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Voice isolation"));
        auto *form = new QFormLayout(&dialog);
        auto *enabled = new QCheckBox(tr("Isolate voice"));
        enabled->setObjectName("voiceIsolationEnabled");
        enabled->setChecked(current.value("on").toBool(true));
        form->addRow(enabled);
        auto *amount = new QDoubleSpinBox;
        amount->setObjectName("voiceIsolationAmount");
        amount->setRange(0, 100);
        amount->setDecimals(1);
        amount->setSuffix("%");
        amount->setValue(current.value("amount").toDouble(100));
        form->addRow(tr("Remove background"), amount);

        auto *configuration = new QWidget;
        auto *settings = new QFormLayout(configuration);
        settings->setContentsMargins(0, 0, 0, 0);
        auto *command = new QLineEdit(preferences.value("voiceIsolation/executable",
            QStringLiteral("sherpa-onnx-offline-source-separation")).toString());
        command->setObjectName("voiceSeparatorExecutable");
        auto *model = new QLineEdit(preferences.value("voiceIsolation/model").toString());
        model->setObjectName("voiceSeparationModel");
        const auto addFile = [&](const QString &label, QLineEdit *field, const QString &filter) {
            auto *row = new QHBoxLayout;
            row->addWidget(field, 1);
            auto *browse = new QPushButton(tr("Browse..."));
            row->addWidget(browse);
            settings->addRow(label, row);
            connect(browse, &QPushButton::clicked, &dialog, [&, field, label, filter] {
                const auto path = QFileDialog::getOpenFileName(&dialog, label, field->text(), filter);
                if (!path.isEmpty()) field->setText(path);
            });
        };
        addFile(tr("Separation command"), command, tr("All files (*)"));
        addFile(tr("UVR model"), model, tr("ONNX models (*.onnx)"));
        form->addRow(configuration);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        form->addRow(buttons);
        const auto refresh = [&] {
            amount->setEnabled(enabled->isChecked());
            const bool prepare = enabled->isChecked() && amount->value() > 0 && !ready;
            configuration->setVisible(prepare);
            buttons->button(QDialogButtonBox::Ok)->setEnabled(!prepare ||
                (!command->text().trimmed().isEmpty() && !model->text().trimmed().isEmpty()));
        };
        connect(enabled, &QCheckBox::toggled, &dialog, refresh);
        connect(amount, qOverload<double>(&QDoubleSpinBox::valueChanged), &dialog, refresh);
        connect(command, &QLineEdit::textChanged, &dialog, refresh);
        connect(model, &QLineEdit::textChanged, &dialog, refresh);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        refresh();
        dialog.resize(585, dialog.sizeHint().height());
        if (dialog.exec() != QDialog::Accepted) return;

        QStringList arguments{"--voice-isolation", enabled->isChecked() ? "on" : "off",
                              QString::number(amount->value()), "--selected-clip", id, "--ffmpeg", ffmpeg_};
        if (enabled->isChecked() && amount->value() > 0 && !ready) {
            const auto appData = QStandardPaths::writableLocation(QStandardPaths::AppLocalDataLocation);
            if (appData.isEmpty()) {
                QMessageBox::warning(this, tr("Voice isolation"), tr("Could not locate the Editroom data directory."));
                return;
            }
            const auto executable = command->text().trimmed();
            const auto modelPath = model->text().trimmed();
            preferences.setValue("voiceIsolation/executable", executable);
            preferences.setValue("voiceIsolation/model", modelPath);
            arguments << "--voice-separator" << executable << "--voice-model" << modelPath
                      << "--voice-cache" << QDir(appData).filePath("voice-isolation");
            statusBar()->showMessage(tr("Separating the voice..."));
        }
        applyTimelineEdit(arguments);
    }

    void selectSequenceColor() {
        const QStringList modes{tr("SDR · Rec.709"), tr("HDR · HLG (Rec.2020)")};
        bool accepted = false;
        const auto choice = QInputDialog::getItem(this, tr("Sequence color space"), tr("Color space"), modes,
                                                   hdrSequence_ ? 1 : 0, false, &accepted);
        if (!accepted) return;
        const bool hdr = choice == modes.last();
        if (hdr != hdrSequence_) applyTimelineEdit({"--sequence-color", hdr ? "hlg" : "sdr"});
    }

    void setSourceColor() {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (!sourceColorAction_->isEnabled() || !clip) return;
        const auto id = clip->id;
        const auto current = clip->sourceColorMode;
        const QStringList modes{"auto", "sdr", "hlg", "pq", "apple-log", "apple-log-2"};
        const QStringList labels{tr("Detect from media"), tr("Standard dynamic range"), tr("HDR · HLG"),
                                 tr("HDR · PQ"), tr("Apple Log"), tr("Apple Log 2")};
        bool accepted = false;
        const auto label = QInputDialog::getItem(this, tr("Source color profile"), tr("Interpret this source as"),
            labels, std::max(0, static_cast<int>(modes.indexOf(current))), false, &accepted);
        if (!accepted) return;
        const auto mode = modes.value(labels.indexOf(label));
        if (!mode.isEmpty() && mode != current) applyTimelineEdit({"--source-color", mode, "--selected-clip", id});
    }

    void setClipGain() {
        const auto *clip = timeline_->selectedClipOfKind(false);
        if (!clipGainAction_->isEnabled() || !clip) return;
        const auto clipId = clip->id;
        const auto previousGain = clip->gain;
        const auto value = askGain(tr("Audio clip gain"), previousGain);
        if (value) applyTimelineEdit({"--clip-gain", *value, "--selected-clip", clipId});
    }

    void addSolid() {
        if (!addSolidAction_->isEnabled()) return;
        const auto color = QColorDialog::getColor(QColor("#292933"), this, tr("Solid color"),
                                                   QColorDialog::ShowAlphaChannel);
        if (!color.isValid()) return;
        const auto hex = color.name(QColor::HexRgb) + QString("%1").arg(color.alpha(), 2, 16, QChar('0'));
        applyTimelineEdit({"--add-solid", QString::number(std::max(0, position_)), "5", hex});
    }

    void editTitle(bool inserting) {
        const auto *clip = timeline_->selectedClipOfKind(true);
        if (inserting ? !addTitleAction_->isEnabled() : !editTitleAction_->isEnabled() || !clip) return;
        const auto clipId = inserting ? QString{} : clip->id;
        const auto style = inserting ? QJsonObject{} : clip->titleStyle;
        QDialog dialog(this);
        dialog.setWindowTitle(inserting ? tr("Insert title") : tr("Edit title"));
        auto *layout = new QFormLayout(&dialog);
        auto *text = new QPlainTextEdit(style.value("string").toString());
        text->setObjectName("titleText");
        text->setPlaceholderText(tr("Enter the title"));
        text->setMinimumHeight(95);
        layout->addRow(tr("Text"), text);

        auto *family = new QFontComboBox;
        const auto initialFamily = style.value("fontName").toString();
        if (!initialFamily.isEmpty()) family->setCurrentFont(QFont(initialFamily));
        layout->addRow(tr("Font"), family);
        auto number = [&](const QString &label, double value, double min, double max, const QString &suffix) {
            auto *input = new QDoubleSpinBox;
            input->setRange(min, max);
            input->setDecimals(1);
            input->setSuffix(suffix);
            input->setValue(value);
            layout->addRow(label, input);
            return input;
        };
        auto *size = number(tr("Size"), style.value("size").toDouble(110), 1, 1080, tr(" px"));
        auto *x = number(tr("Horizontal position"), 100 * style.value("x").toDouble(0.5), -100, 200, "%");
        auto *y = number(tr("Vertical position"), 100 * style.value("y").toDouble(0.5), -100, 200, "%");
        auto *bold = new QCheckBox(tr("Bold"));
        bold->setChecked(style.value("bold").toBool(true));
        layout->addRow(QString{}, bold);
        const auto readColor = [](const QJsonObject &value, double fallback) {
            return QColor::fromRgbF(value.value("r").toDouble(fallback), value.value("g").toDouble(fallback),
                                    value.value("b").toDouble(fallback), value.value("a").toDouble(1));
        };
        const auto addColor = [&](const QString &label, const QString &title, QColor &color, const char *name,
                                  QColorDialog::ColorDialogOptions options = QColorDialog::ShowAlphaChannel) {
            auto *picker = new QPushButton(color.name(options ? QColor::HexArgb : QColor::HexRgb));
            picker->setObjectName(name);
            connect(picker, &QPushButton::clicked, &dialog, [&dialog, &color, picker, title, options] {
                const auto value = QColorDialog::getColor(color, &dialog, title, options);
                if (!value.isValid()) return;
                color = value;
                picker->setText(color.name(options ? QColor::HexArgb : QColor::HexRgb));
            });
            layout->addRow(label, picker);
            return picker;
        };
        const auto colorData = [](const QColor &color) {
            return QJsonObject{{"r", color.redF()}, {"g", color.greenF()}, {"b", color.blueF()}, {"a", color.alphaF()}};
        };
        auto color = readColor(style.value("color").toObject(), 1);
        addColor(tr("Color"), tr("Title color"), color, "titleColor");

        auto outline = style.value("outline").toObject();
        auto *outlineEnabled = new QCheckBox(tr("Outline"));
        outlineEnabled->setObjectName("titleOutlineEnabled");
        outlineEnabled->setChecked(outline.value("on").toBool());
        layout->addRow(QString{}, outlineEnabled);
        auto outlineColor = readColor(outline.value("color").toObject(), 0);
        auto *outlinePicker = addColor(tr("Outline color"), tr("Title outline color"), outlineColor, "titleOutlineColor");
        const auto originalWidth = outline.value("width").toDouble(6);
        auto *outlineWidth = number(tr("Outline width"), originalWidth, 0, std::max(40.0, originalWidth), tr(" px"));
        outlineWidth->setObjectName("titleOutlineWidth");
        outlinePicker->setEnabled(outlineEnabled->isChecked());
        outlineWidth->setEnabled(outlineEnabled->isChecked());
        connect(outlineEnabled, &QCheckBox::toggled, outlinePicker, &QPushButton::setEnabled);
        connect(outlineEnabled, &QCheckBox::toggled, outlineWidth, &QDoubleSpinBox::setEnabled);

        auto shadow = style.value("shadow").toObject();
        auto *shadowEnabled = new QCheckBox(tr("Shadow"));
        shadowEnabled->setObjectName("titleShadowEnabled");
        shadowEnabled->setChecked(shadow.value("on").toBool());
        layout->addRow(QString{}, shadowEnabled);
        auto shadowColor = readColor(shadow.value("color").toObject(), 0);
        auto *shadowPicker = addColor(tr("Shadow color"), tr("Title shadow color"), shadowColor, "titleShadowColor", {});
        auto *shadowOpacity = number(tr("Shadow opacity"), 100 * shadow.value("opacity").toDouble(0.6), 0, 100, "%");
        const auto blur = shadow.value("blur").toDouble(14);
        auto *shadowBlur = number(tr("Shadow blur"), blur, 0, std::max(60.0, blur), tr(" px"));
        const auto distance = shadow.value("distance").toDouble(5);
        auto *shadowDistance = number(tr("Shadow distance"), distance, std::min(0.0, distance),
                                      std::max(60.0, distance), tr(" px"));
        shadowOpacity->setObjectName("titleShadowOpacity");
        shadowBlur->setObjectName("titleShadowBlur");
        shadowDistance->setObjectName("titleShadowDistance");
        const QList<QWidget *> shadowControls{shadowPicker, shadowOpacity, shadowBlur, shadowDistance};
        for (auto *control : shadowControls) {
            control->setEnabled(shadowEnabled->isChecked());
            connect(shadowEnabled, &QCheckBox::toggled, control, &QWidget::setEnabled);
        }

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        connect(text, &QPlainTextEdit::textChanged, &dialog, [&] {
            buttons->button(QDialogButtonBox::Ok)->setEnabled(!text->toPlainText().trimmed().isEmpty());
        });
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        buttons->button(QDialogButtonBox::Ok)->setEnabled(!text->toPlainText().trimmed().isEmpty());
        layout->addRow(buttons);
        if (dialog.exec() != QDialog::Accepted) return;
        QJsonObject data{{"string", text->toPlainText()}, {"fontName", family->currentFont().family()},
                         {"bold", bold->isChecked()}, {"size", size->value()}, {"color", colorData(color)},
                         {"x", x->value() / 100}, {"y", y->value() / 100}};
        if (outlineEnabled->isChecked() || !outline.isEmpty()) {
            outline["on"] = outlineEnabled->isChecked();
            outline["width"] = outlineWidth->value();
            outline["color"] = colorData(outlineColor);
            data["outline"] = outline;
        }
        if (shadowEnabled->isChecked() || !shadow.isEmpty()) {
            shadow["on"] = shadowEnabled->isChecked();
            shadow["opacity"] = shadowOpacity->value() / 100;
            shadow["blur"] = shadowBlur->value();
            shadow["distance"] = shadowDistance->value();
            shadow["color"] = colorData(shadowColor);
            data["shadow"] = shadow;
        }
        const auto json = QString::fromUtf8(QJsonDocument(data).toJson(QJsonDocument::Compact));
        if (inserting) {
            applyTimelineEdit({"--insert-title", QString::number(std::max(0, position_)), "5", json});
        } else {
            applyTimelineEdit({"--update-title", json, "--selected-clip", clipId});
        }
    }

    void setClipFades(bool video) {
        const auto *clip = timeline_->selectedClipOfKind(video);
        auto *action = video ? videoFadesAction_ : audioFadesAction_;
        if (!action->isEnabled() || !clip) return;
        const auto selected = *clip;
        QDialog dialog(this);
        dialog.setWindowTitle(video ? tr("Video fades") : tr("Audio fades"));
        auto *layout = new QFormLayout(&dialog);
        auto addFade = [&](const QString &label, double seconds, const QString &curve, const char *name) {
            auto *length = new QDoubleSpinBox;
            length->setObjectName(name);
            length->setDecimals(3);
            length->setRange(0, std::floor(selected.duration * 1000) / 1000);
            length->setSingleStep(0.1);
            length->setSuffix(tr(" s"));
            length->setValue(seconds);
            auto *shape = new QComboBox;
            shape->addItem(tr("Linear"), "linear");
            shape->addItem(tr("Exponential"), "easeIn");
            shape->addItem(tr("Logarithmic"), "easeOut");
            shape->addItem(tr("S-Curve"), "smooth");
            shape->setCurrentIndex(std::max(0, shape->findData(curve)));
            auto *row = new QHBoxLayout;
            row->addWidget(length);
            row->addWidget(shape, 1);
            layout->addRow(label, row);
            return std::make_pair(length, shape);
        };
        const auto [in, inCurve] = addFade(tr("Fade in"), selected.fadeIn, selected.fadeInCurve, "fadeInSeconds");
        const auto [out, outCurve] = addFade(tr("Fade out"), selected.fadeOut, selected.fadeOutCurve, "fadeOutSeconds");
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        auto *message = new QLabel(tr("The two fades must fit within the clip."));
        auto update = [&] {
            const bool fits = in->value() + out->value() <= selected.duration + 1e-6;
            buttons->button(QDialogButtonBox::Ok)->setEnabled(fits);
            message->setVisible(!fits);
        };
        connect(in, qOverload<double>(&QDoubleSpinBox::valueChanged), &dialog, update);
        connect(out, qOverload<double>(&QDoubleSpinBox::valueChanged), &dialog, update);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        layout->addRow(message);
        layout->addRow(buttons);
        update();
        if (dialog.exec() != QDialog::Accepted) return;
        const auto decimal = [](double seconds) { return QString::number(seconds, 'f', 3); };
        applyTimelineEdit({video ? "--video-fades" : "--audio-fades", decimal(in->value()),
                           inCurve->currentData().toString(),
                           decimal(out->value()), outCurve->currentData().toString(),
                           "--selected-clip", selected.id});
    }

    std::optional<QString> askGain(const QString &title, double previousGain) {
        bool ok = false;
        const auto value = QInputDialog::getDouble(this, title, tr("Gain (dB)"), previousGain, -60, 12, 1, &ok);
        if (ok && value != previousGain) return QString::number(value, 'f', 1);
        return std::nullopt;
    }

    void addTrack(const QString &kind) {
        applyTimelineEdit({"--add-track", kind});
    }

    void editSequence() {
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Sequence settings"));
        auto *form = new QFormLayout(&dialog);
        auto *preset = new QComboBox;
        preset->addItem(tr("Custom"));
        preset->addItem(tr("4K · 3840 × 2160"), QSize(3840, 2160));
        preset->addItem(tr("1440p · 2560 × 1440"), QSize(2560, 1440));
        preset->addItem(tr("1080p · 1920 × 1080"), QSize(1920, 1080));
        preset->addItem(tr("720p · 1280 × 720"), QSize(1280, 720));
        preset->addItem(tr("Vertical · 1080 × 1920"), QSize(1080, 1920));
        preset->addItem(tr("Vertical 4K · 2160 × 3840"), QSize(2160, 3840));
        preset->addItem(tr("Square · 1080 × 1080"), QSize(1080, 1080));

        auto *width = new QSpinBox;
        auto *height = new QSpinBox;
        width->setObjectName("sequenceWidth");
        height->setObjectName("sequenceHeight");
        width->setRange(std::min(16, frameSize_.width()), std::max(8192, frameSize_.width()));
        height->setRange(std::min(16, frameSize_.height()), std::max(8192, frameSize_.height()));
        width->setSingleStep(2);
        height->setSingleStep(2);
        width->setValue(frameSize_.width());
        height->setValue(frameSize_.height());
        const auto refreshPreset = [=] {
            const QSignalBlocker block(preset);
            preset->setCurrentIndex(std::max(0, preset->findData(QSize(width->value(), height->value()))));
        };
        refreshPreset();
        connect(preset, QOverload<int>::of(&QComboBox::activated), &dialog, [=](int index) {
            if (!index) return;
            const auto size = preset->itemData(index).toSize();
            const QSignalBlocker blockWidth(width), blockHeight(height);
            width->setValue(size.width());
            height->setValue(size.height());
        });
        connect(width, QOverload<int>::of(&QSpinBox::valueChanged), &dialog, refreshPreset);
        connect(height, QOverload<int>::of(&QSpinBox::valueChanged), &dialog, refreshPreset);

        auto *rate = new QComboBox;
        rate->setObjectName("sequenceFrameRate");
        int current = -1;
        for (const auto *option : {"24000/1001", "24", "25", "30000/1001", "30", "50",
                                   "60000/1001", "60", "100", "120000/1001", "120"}) {
            const auto value = QString::fromLatin1(option);
            const auto fps = framesPerSecond(value);
            const auto label = QString::number(fps, 'f', std::floor(fps) == fps ? 0 : 3);
            if (std::abs(fps - fps_) < 0.001) {
                current = rate->count();
                rate->addItem(label, frameRate_);
            } else {
                rate->addItem(label, value);
            }
        }
        if (current < 0) {
            current = rate->count();
            rate->addItem(QString::number(fps_, 'g', 7), frameRate_);
        }
        rate->setCurrentIndex(current);

        form->addRow(tr("Frame size"), preset);
        form->addRow(tr("Width"), width);
        form->addRow(tr("Height"), height);
        form->addRow(tr("Frames per second"), rate);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        form->addRow(buttons);
        if (dialog.exec() != QDialog::Accepted) return;
        const QSize size(width->value() / 2 * 2, height->value() / 2 * 2);
        const auto selectedRate = rate->currentData().toString();
        if (size == frameSize_ && selectedRate == frameRate_) return;
        applyTimelineEdit({"--sequence", QString::number(size.width()), QString::number(size.height()), selectedRate});
    }

    const TimelineMarker *findMarker(const QString &id) const {
        const auto found = std::find_if(markers_.begin(), markers_.end(),
                                        [&](const auto &marker) { return marker.id == id; });
        return found == markers_.end() ? nullptr : &*found;
    }

    static bool canAlignMusicOnTrack(const TimelineTrack &track) {
        return track.video && !track.locked && !track.hidden && track.clips.size() > 1;
    }

    void editMusicBeats(bool align) {
        const auto *music = timeline_->selectedClipOfKind(false, true);
        if (!music || music->offline) return;
        QStringList arguments{"--selected-clip", music->id, "--ffmpeg", ffmpeg_};
        if (align) {
            QStringList labels, tracks;
            for (const auto &track : timeline_->tracks()) {
                if (!canAlignMusicOnTrack(track)) continue;
                labels << tr("Video %1").arg(track.number);
                tracks << track.id;
            }
            if (tracks.isEmpty()) return;
            bool ok = false;
            const auto target = QInputDialog::getItem(this, tr("Align cuts to music beats"),
                tr("Video track"), labels, 0, false, &ok);
            if (!ok) return;
            arguments << "--align-cuts-to-beat" << tracks.at(labels.indexOf(target));
        } else {
            arguments << "--add-beat-markers";
        }
        statusBar()->showMessage(tr("Detecting music beats..."));
        applyTimelineEdit(arguments);
    }

    void addMarker() {
        const int frame = std::max(0, position_);
        const auto found = std::find_if(markers_.begin(), markers_.end(),
                                        [=](const auto &marker) { return marker.frame == frame; });
        if (found != markers_.end()) showMarker(found->id);
        else applyTimelineEdit({"--add-marker", QString::number(frame)});
    }

    void updateMarker(const TimelineMarker &marker, int frame, const QString &name, const QString &tint) {
        if (frame == marker.frame && name == marker.name && tint == marker.tint) return;
        const QJsonObject settings{{"frame", frame}, {"name", name}, {"tint", tint}};
        applyTimelineEdit({"--edit-marker", marker.id, QString::fromUtf8(QJsonDocument(settings).toJson(QJsonDocument::Compact))});
    }

    void showMarker(const QString &id) {
        if (!addMarkerAction_->isEnabled()) return;
        const auto *found = findMarker(id);
        if (!found) return;
        const auto marker = *found;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Edit timeline marker"));
        auto *form = new QFormLayout(&dialog);
        auto *name = new QLineEdit(marker.name);
        name->setObjectName("markerName");
        auto *position = new QSpinBox;
        position->setObjectName("markerFrame");
        position->setRange(0, std::max(frames_, marker.frame));
        position->setValue(marker.frame);
        auto *tint = new QComboBox;
        tint->setObjectName("markerTint");
        tint->addItem(tr("White"), "white");
        tint->addItem(tr("Yellow"), "yellow");
        tint->addItem(tr("Green"), "green");
        tint->addItem(tr("Blue"), "blue");
        tint->addItem(tr("Purple"), "purple");
        tint->addItem(tr("Red"), "red");
        tint->setCurrentIndex(std::max(0, tint->findData(marker.tint)));
        form->addRow(tr("Name"), name);
        form->addRow(tr("Frame"), position);
        form->addRow(tr("Color"), tint);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        auto *remove = buttons->addButton(tr("Delete marker"), QDialogButtonBox::DestructiveRole);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        constexpr int Deleted = 2;
        connect(remove, &QPushButton::clicked, &dialog, [&dialog] { dialog.done(Deleted); });
        form->addRow(buttons);
        const auto result = dialog.exec();
        if (result == Deleted) applyTimelineEdit({"--remove-marker", marker.id});
        else if (result == QDialog::Accepted)
            updateMarker(marker, position->value(), name->text(), tint->currentData().toString());
    }

    void showMarkers(const std::vector<TimelineMarker> &markers) {
        markers_ = markers;
        markerList_->clear();
        for (const auto &marker : markers_) {
            const auto name = marker.name.isEmpty() ? tr("Unnamed marker") : QString(marker.name).replace("&", "&&");
            markerList_->addAction(tr("%1 · Frame %2").arg(name).arg(marker.frame), this, [this, marker] {
                seek(marker.frame);
                showMarker(marker.id);
            });
        }
    }

    void copySelection() {
        if (!timeline_->canEditSelection() || room_.isEmpty()) return;
        // Workspace revisions are immutable and remain available across project opens.
        clipboard_ = {room_, timeline_->selectedClips(), documentSerial_};
        statusBar()->showMessage(tr("Copied timeline selection"), 2000);
        updateActions();
    }

    bool appendSelectionFile(QStringList &arguments, const QStringList &clips) {
        if (clips.size() < 2) return true;
        auto file = std::make_unique<QTemporaryFile>(workspace_.filePath("selection-XXXXXX.json"));
        const auto contents = QJsonDocument(QJsonArray::fromStringList(clips)).toJson(QJsonDocument::Compact);
        if (!file->open() || file->write(contents) != contents.size() || !file->flush()) {
            statusBar()->showMessage(tr("Could not write the timeline selection"), 5000);
            return false;
        }
        file->close();
        arguments << "--selection-file" << file->fileName();
        selectionFile_ = std::move(file);
        return true;
    }

    void copyGrade() {
        if (!copyGradeAction_->isEnabled()) return;
        gradeClipboard_ = {room_, timeline_->selectedClip()};
        statusBar()->showMessage(tr("Copied clip grade"), 2000);
        updateActions();
    }

    void pasteGrade() {
        if (!pasteGradeAction_->isEnabled()) return;
        applyTimelineEdit({"--paste-grade", gradeClipboard_.room, gradeClipboard_.clip,
                           "--selected-clip", timeline_->selectedClip()});
    }

    void rippleTrim(bool head) {
        const auto *action = head ? rippleHeadAction_ : rippleTailAction_;
        if (!action->isEnabled()) return;
        QStringList arguments{head ? "--ripple-trim-head" : "--ripple-trim-tail", QString::number(position_)};
        const auto selected = timeline_->selectedClip();
        if (!selected.isEmpty()) arguments << "--selected-clip" << selected;
        applyTimelineEdit(arguments, playingVideo_);
    }

    bool applyTimelineEdit(const QStringList &edit, bool resumePlayback = false) {
        if (!openButton_->isEnabled() || room_.isEmpty()) return false;
        const auto target = nextWorkingCopy();
        if (target.isEmpty()) return false;
        QStringList arguments{room_};
        arguments << edit << "--save-copy" << target;
        if (resumePlayback) pausePlayback(false);
        resumeAfterEdit_ = resumePlayback;
        loadProject(LoadMode::Edit, target, position_, arguments);
        return true;
    }

    void setTrackDucking(const QString &trackId, const QString &voiceId, double decibels) {
        QDialog dialog(this);
        dialog.setWindowTitle(tr("Audio ducking"));
        auto *layout = new QFormLayout(&dialog);
        auto *voice = new QComboBox;
        voice->setObjectName("duckVoiceTrack");
        voice->addItem(tr("None"), "none");
        for (const auto &track : timeline_->tracks()) {
            if (track.video || track.id == trackId) continue;
            voice->addItem(tr("A%1").arg(track.number), track.id);
            if (track.id.compare(voiceId, Qt::CaseInsensitive) == 0)
                voice->setCurrentIndex(voice->count() - 1);
        }
        layout->addRow(tr("Duck under"), voice);
        auto *amount = new QDoubleSpinBox;
        amount->setObjectName("duckAmount");
        amount->setRange(-60, 0);
        amount->setSuffix(tr(" dB"));
        amount->setValue(decibels);
        layout->addRow(tr("Gain during speech"), amount);
        const auto refresh = [=] { amount->setEnabled(voice->currentIndex() != 0); };
        connect(voice, QOverload<int>::of(&QComboBox::currentIndexChanged), &dialog, refresh);
        refresh();
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        layout->addRow(buttons);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;
        applyTimelineEdit({"--track-duck", trackId, voice->currentData().toString(), QString::number(amount->value())});
    }

    void showTrackMenu(const TimelineTrack &track, const QPoint &position, int gap) {
        if (!openButton_->isEnabled() || room_.isEmpty()) return;
        QMenu controls(this);
        QAction *closeGap = nullptr;
        if (gap >= 0) {
            closeGap = controls.addAction(tr("Close gap"));
            closeGap->setObjectName("closeTrackGap");
            closeGap->setEnabled(!track.locked);
            controls.addSeparator();
        }
        const auto addToggle = [&](const QString &label, const char *field, bool value) {
            auto *action = controls.addAction(label);
            action->setCheckable(true);
            action->setChecked(value);
            action->setData(QString::fromLatin1(field));
        };
        const auto trackId = track.id;
        QAction *gain = nullptr;
        QAction *duck = nullptr;
        const auto currentGain = track.gain;
        const auto duckUnder = track.duckUnder;
        const auto duckDB = track.duckDB;
        if (track.video) {
            addToggle(tr("Hide video track"), "hidden", track.hidden);
        } else {
            addToggle(tr("Mute audio track"), "muted", track.muted);
            addToggle(tr("Solo audio track"), "solo", track.solo);
            gain = controls.addAction(tr("Track gain (%1 dB)...").arg(currentGain, 0, 'f', 1));
            duck = controls.addAction(tr("Audio ducking..."));
            duck->setObjectName("trackDucking");
        }
        controls.addSeparator();
        addToggle(tr("Lock track"), "locked", track.locked);
        controls.addSeparator();
        auto *remove = controls.addAction(tr("Remove track..."));
        remove->setEnabled(track.removable);
        const auto count = int(track.clips.size());
        const auto name = QString("%1%2").arg(track.video ? "V" : "A").arg(track.number);
        const auto *action = controls.exec(position);
        if (!action || !openButton_->isEnabled()) return;
        if (action == closeGap) {
            applyTimelineEdit({"--close-gap", trackId, QString::number(gap)});
        } else if (action == gain) {
            const auto value = askGain(tr("Track gain"), currentGain);
            if (value) applyTimelineEdit({"--track-setting", trackId, "gainDB", *value});
        } else if (action == duck) {
            setTrackDucking(trackId, duckUnder, duckDB);
        } else if (action == remove) {
            if (count && QMessageBox::question(this, tr("Remove track"),
                    tr("Remove %1 and its %n clip(s)?", nullptr, count).arg(name)) != QMessageBox::Yes) return;
            applyTimelineEdit({"--remove-track", trackId});
        } else {
            applyTimelineEdit({"--track-setting", trackId, action->data().toString(),
                            action->isChecked() ? "on" : "off"});
        }
    }


    void chooseVideoFraming() {
        if (frameSize_.isEmpty() || !exportButton_->isEnabled()) return;
        QDialog dialog(this);
        dialog.setWindowTitle(tr("MP4 framing"));
        auto *layout = new QFormLayout(&dialog);
        auto *shape = new QComboBox;
        shape->setObjectName("exportVideoShape");
        shape->addItem(tr("Sequence shape"), "original");
        shape->addItem(tr("Vertical 9:16"), "vertical");
        shape->addItem(tr("Square 1:1"), "square");
        shape->addItem(tr("Portrait 4:5"), "portrait");
        shape->setCurrentIndex(shape->findData(exportShape_));
        layout->addRow(tr("Shape"), shape);

        auto *resolution = new QComboBox;
        resolution->setObjectName("exportVideoSize");
        resolution->addItem(tr("Source resolution"), 0);
        for (const int size : {360, 480, 720, 1080, 1440, 2160})
            resolution->addItem(tr("%1 px").arg(size), size);
        resolution->setCurrentIndex(resolution->findData(exportSize_));
        layout->addRow(tr("Resolution"), resolution);

        auto *dimensions = new QLabel;
        dimensions->setObjectName("exportVideoDimensions");
        layout->addRow(tr("Output"), dimensions);
        const auto *frame = previewFrames_.object(position_);
        auto *picture = new FramingPreview(frame ? *frame : QPixmap{});
        picture->setObjectName("exportCropPreview");
        layout->addRow(picture);

        auto *x = new QDoubleSpinBox;
        auto *y = new QDoubleSpinBox;
        const auto setCenter = [](QDoubleSpinBox *field, const QString &name, double center) {
            field->setObjectName(name);
            field->setRange(0, 100);
            field->setDecimals(1);
            field->setValue(center * 100);
            field->setSuffix("%");
        };
        setCenter(x, "exportVideoX", exportCenter_.x());
        setCenter(y, "exportVideoY", exportCenter_.y());
        layout->addRow(tr("Horizontal center"), x);
        layout->addRow(tr("Vertical center"), y);
        const auto refresh = [&] {
            const auto even = [](double value) { return std::max(2, 2 * int(std::floor(value / 2 + 0.5))); };
            const int side = resolution->currentData().toInt();
            const int shortSide = even(side ? side : std::min(frameSize_.width(), frameSize_.height()));
            const int height = even(side ? side : frameSize_.height());
            const QSize sizes[] = {{even(double(height) * frameSize_.width() / frameSize_.height()), height},
                                   {shortSide, even(shortSide * 16.0 / 9.0)}, {shortSide, shortSide},
                                   {shortSide, even(shortSide * 5.0 / 4.0)}};
            const auto output = sizes[shape->currentIndex()];
            dimensions->setText(tr("%1 × %2").arg(output.width()).arg(output.height()));
            picture->setFraming(frameSize_, output, {x->value() / 100, y->value() / 100});
        };
        connect(shape, QOverload<int>::of(&QComboBox::currentIndexChanged), &dialog, refresh);
        connect(resolution, QOverload<int>::of(&QComboBox::currentIndexChanged), &dialog, refresh);
        connect(x, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, refresh);
        connect(y, QOverload<double>::of(&QDoubleSpinBox::valueChanged), &dialog, refresh);
        picture->moveCenter = [=](QPointF center) {
            x->setValue(center.x() * 100);
            y->setValue(center.y() * 100);
        };
        refresh();

        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel);
        layout->addRow(buttons);
        connect(buttons, &QDialogButtonBox::accepted, &dialog, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        if (dialog.exec() != QDialog::Accepted) return;
        exportShape_ = shape->currentData().toString();
        exportSize_ = resolution->currentData().toInt();
        exportCenter_ = {x->value() / 100, y->value() / 100};
    }

    void chooseExport(const QString &extension, const QString &filter, bool rangeOnly = false) {
        const QFileInfo project(document_);
        const auto suggested = project.dir().filePath(project.completeBaseName()
                                                       + (rangeOnly ? "-range" : "") + extension);
        auto filename = QFileDialog::getSaveFileName(this, tr("Export"), suggested, filter,
                                                     nullptr, QFileDialog::DontConfirmOverwrite);
        if (filename.isEmpty()) return;
        if (!filename.endsWith(extension, Qt::CaseInsensitive)) filename += extension;
        QSettings().setValue("export/folder", QFileInfo(filename).absolutePath());
        exportTo(filename, rangeOnly);
    }

    void run(QProcess &process, const QStringList &arguments, const QString &python = {}) {
        const QDir executable(QCoreApplication::applicationDirPath());
        auto script = executable.filePath("room_probe.py");
#ifdef EDITROOM_INSTALLED_BACKEND
        if (!QFileInfo::exists(script))
            script = executable.filePath(QStringLiteral(EDITROOM_INSTALLED_BACKEND));
#endif
        QStringList parameters{"-B", script};
        parameters << arguments;
        process.start(python.isEmpty() ? python_ : python, parameters, QIODevice::ReadOnly);
    }

    void connectJob(QProcess &process, std::function<void(bool)> complete) {
        connect(&process, qOverload<int, QProcess::ExitStatus>(&QProcess::finished),
                this, [complete](int code, QProcess::ExitStatus status) {
            complete(status == QProcess::NormalExit && code == 0);
        });
        connect(&process, &QProcess::errorOccurred, this, [complete](QProcess::ProcessError error) {
            if (error == QProcess::FailedToStart) complete(false);
        });
    }

    void loadProject(LoadMode mode, const QString &target, int frame, const QStringList &arguments) {
        clearScrubAudition();
        loadMode_ = mode;
        previous_ = {room_, position_, in_, out_};
        opening_ = target;
        openingFrame_ = frame;
        run(load_, arguments);
        updateActions();
    }

    void restoreRevision(LoadMode mode) {
        const auto *action = mode == LoadMode::Undo ? undoAction_ : redoAction_;
        if (!action->isEnabled()) return;
        const auto &revision = (mode == LoadMode::Undo ? undo_ : redo_).back();
        statusBar()->showMessage(mode == LoadMode::Undo ? tr("Undoing edit...") : tr("Redoing edit..."));
        loadProject(mode, revision.filename, revision.frame, {revision.filename});
    }

    Revision applyRevision(const ProjectView &project) {
        switch (loadMode_) {
        case LoadMode::Open:
        case LoadMode::New:
            undo_.clear();
            redo_.clear();
            return {opening_, openingFrame_, project.inPoint, project.outPoint};
        case LoadMode::Edit:
        case LoadMode::Import:
        case LoadMode::Relink: {
            undo_.push_back(previous_);
            redo_.clear();
            const auto retime = [&](int position) {
                if (position < 0 || fps_ == project.fps) return position;
                return std::min(project.frames, qRound(position * project.fps / fps_));
            };
            return {opening_, project.focusFrame < 0 ? retime(openingFrame_) : project.focusFrame,
                    retime(previous_.inPoint), retime(previous_.outPoint)};
        }
        case LoadMode::Undo:
        case LoadMode::Redo: {
            auto &source = loadMode_ == LoadMode::Undo ? undo_ : redo_;
            auto &destination = loadMode_ == LoadMode::Undo ? redo_ : undo_;
            const auto revision = source.back();
            destination.push_back(previous_);
            source.pop_back();
            return revision;
        }
        case LoadMode::Save:
        case LoadMode::SaveAs:
        case LoadMode::RefreshMedia:
            return previous_;
        }
        return {};
    }

    QString projectErrorTitle() const {
        switch (loadMode_) {
        case LoadMode::Open: return tr("Could not open project");
        case LoadMode::New: return tr("Could not create project");
        case LoadMode::Save: return tr("Could not save project");
        case LoadMode::SaveAs: return tr("Could not save project copy");
        case LoadMode::Edit: return tr("Could not save project edit");
        case LoadMode::Import: return tr("Could not import media");
        case LoadMode::Relink: return tr("Could not relink media");
        case LoadMode::RefreshMedia: return tr("Could not refresh media");
        case LoadMode::Undo: return tr("Could not undo edit");
        case LoadMode::Redo: return tr("Could not redo edit");
        }
        return {};
    }

    QString projectStatus(const QString &name) const {
        switch (loadMode_) {
        case LoadMode::Open: return tr("Opened %1").arg(name);
        case LoadMode::New:
        case LoadMode::Save:
        case LoadMode::SaveAs: return tr("Saved %1").arg(name);
        case LoadMode::Edit: return tr("Edit applied");
        case LoadMode::Import: return folderImport_ ? tr("Linked media folders refreshed") : tr("Media imported");
        case LoadMode::RefreshMedia: return tr("Linked media folders refreshed");
        case LoadMode::Relink: return tr("Media relinked");
        case LoadMode::Undo: return tr("Undid edit");
        case LoadMode::Redo: return tr("Redid edit");
        }
        return {};
    }

    void finishOpen(bool ok) {
        const bool resume = std::exchange(resumeAfterEdit_, false);
        selectionFile_.reset();
        const auto agentReply = std::exchange(mcpLoadReply_, {});
        const auto planFile = std::exchange(activePlanFile_, {});
        if (!planFile.isEmpty()) QFile::remove(planFile);
        if (closing_) {
            if (agentReply) agentReply({{"error", tr("Editroom is closing.")}});
            operationFinished();
            return;
        }
        const auto project = ok ? decodeTimeline(load_.readAllStandardOutput()) : ProjectView{};
        const bool saving = loadMode_ == LoadMode::Save || loadMode_ == LoadMode::SaveAs;
        const bool opening = loadMode_ == LoadMode::Open || loadMode_ == LoadMode::New;
        if (project.fps <= 0 || ((saving || opening) && project.documentHash.isEmpty())) {
            const auto details = ok ? tr("Invalid timeline response from the media backend.") : backendError(load_);
            statusBar()->clearMessage();
            afterSave_ = {};
            if (loadMode_ == LoadMode::Import) pendingImport_.clear();
            if (agentReply) agentReply({{"error", details}});
            else if (!finishStartupPreviewCheck(details)) QMessageBox::warning(this, projectErrorTitle(), details);
            operationFinished();
            if (resume && frames_ && !closing_) beginPlayback();
            return;
        }

        if (saving || opening) {
            document_ = pendingDocument_;
            documentHash_ = project.documentHash;
        }
        if (saving) {
            saved_ = previous_;
            statusBar()->showMessage(projectStatus(QFileInfo(document_).fileName()), 4000);
            auto next = std::exchange(afterSave_, {});
            operationFinished();
            if (agentReply) {
                auto result = mcpPosition();
                result.insert("saved", true);
                agentReply({{"result", result}});
            }
            if (next) next();
            return;
        }

        if (loadMode_ == LoadMode::Import) {
            if (project.unchangedImport) {
                pendingImport_.clear();
                QFile::remove(opening_);
                if (folderImport_) {
                    loadMode_ = LoadMode::RefreshMedia;
                } else {
                    statusBar()->showMessage(tr("These files are already in the media library."), 4000);
                    operationFinished();
                    return;
                }
            }
            if (!project.sequenceSuggestion.isEmpty() && offerSequenceMatch(project.sequenceSuggestion)) {
                const auto unused = opening_;
                if (startImport(true)) {
                    QFile::remove(unused);
                    return;
                }
            }
            pendingImport_.clear();
        }
        const bool retainSelection = loadMode_ == LoadMode::RefreshMedia || (loadMode_ == LoadMode::Import && folderImport_);
        const auto selectedClips = retainSelection ? timeline_->selectedClips() : QStringList{};
        const auto *selectedAsset = retainSelection ? mediaList_->currentItem() : nullptr;
        const auto selectedAssetId = selectedAsset ? selectedAsset->data(AssetIdRole).toString() : QString{};
        resetPlayback();
        if (opening) ++documentSerial_;
        const auto revision = applyRevision(project);
        room_ = revision.filename;
        if (loadMode_ != LoadMode::RefreshMedia) ++mcpRevisionNumber_;
        frames_ = project.frames;
        folderCount_ = project.folderCount;
        captionsVisible_ = project.captionsVisible;
        captionStyle_ = project.captionStyle;
        captionCues_ = project.captionCues;
        fps_ = project.fps;
        frameSize_ = QSize(project.width, project.height);
        frameRate_ = project.frameRate;
        hdrSequence_ = project.hdr;
        mediaList_->clear();
        QStringList mediaPaths;
        for (const auto &asset : project.media) {
            if (!asset.offline) mediaPaths.append(asset.path);
            auto *item = new QListWidgetItem(asset.offline ? tr("%1 (offline)").arg(asset.name) : asset.name,
                                             mediaList_);
            if (asset.offline) item->setForeground(QColor("#ebba92"));
            const auto path = QDir::toNativeSeparators(asset.path);
            item->setToolTip(asset.offline ? tr("Double-click to locate this file\n%1").arg(path) : path);
            item->setData(FirstFrameRole, asset.firstFrame);
            item->setData(AssetIdRole, asset.id);
            item->setData(AssetPathRole, asset.path);
            item->setData(AssetOfflineRole, asset.offline);
            item->setData(AssetKindRole, asset.kind);
            item->setData(AssetDurationRole, asset.duration);
            item->setData(AssetSourceStampRole, asset.sourceStamp);
            if (asset.id == selectedAssetId) mediaList_->setCurrentItem(item);
        }
        if (opening || loadMode_ == LoadMode::Relink) {
            mediaIndexFile_.reset();
            transcriptIndexRequested_ = false;
            sceneIndexRequested_ = false;
        }
        const bool indexChangedMedia = opening || loadMode_ == LoadMode::Import || loadMode_ == LoadMode::Relink
            || loadMode_ == LoadMode::RefreshMedia || mediaPaths != mediaIndexSources_;
        mediaIndexSources_ = std::move(mediaPaths);
        if (indexChangedMedia) requestMediaIndex();
        showMarkers(project.markers);
        timeline_->setProject(frames_, fps_, project.tracks, project.markers);
        projectHasScrubAudio_ = std::any_of(project.tracks.cbegin(), project.tracks.cend(), [](const auto &track) {
            return !track.video && track.enabled && std::any_of(track.clips.cbegin(), track.clips.cend(),
                [](const auto &clip) { return !clip.offline; });
        });
        if (!projectHasScrubAudio_) audioScrubber_.stop();
        if (opening) timeline_->zoomToFit();
        requestWaveforms();
        if (!project.focusClips.isEmpty()) timeline_->selectClips(project.focusClips);
        else if (!project.focusClip.isEmpty()) timeline_->selectClip(project.focusClip);
        else if (!selectedClips.isEmpty()) timeline_->selectClips(selectedClips);
        in_ = revision.inPoint <= frames_ ? revision.inPoint : -1;
        out_ = revision.outPoint <= frames_ ? revision.outPoint : -1;
        if (opening) saved_ = {room_, revision.frame, in_, out_};
        showRange();
        position_ = -1;
        if (frames_) {
            preview_->showFrame({}, tr("Loading frame..."));
            seek(std::min(revision.frame, frames_ - 1));
        } else {
            ++requested_;
            seekTimer_.stop();
            previewState_->clear();
            positionLabel_->clear();
            preview_->showFrame({}, tr("The timeline is empty"));
            finishStartupPreviewCheck(tr("The timeline is empty."));
        }
        const auto name = QFileInfo(document_).fileName();
        if (project.skippedImport)
            statusBar()->showMessage(tr("Skipped %n unreadable media file(s).", nullptr, project.skippedImport), 5000);
        else statusBar()->showMessage(projectStatus(name), 4000);
        operationFinished();
        if (agentReply) {
            auto result = mcpPosition();
            if (!project.addedClips.isEmpty()) result.insert("added", project.addedClips);
            for (auto field = project.editResult.constBegin(); field != project.editResult.constEnd(); ++field)
                result.insert(field.key(), field.value());
            if (loadMode_ == LoadMode::Import || loadMode_ == LoadMode::RefreshMedia) {
                result.insert("imported", project.importedMedia);
                result.insert("failed", project.skippedImport);
            }
            agentReply({{"result", result}});
        }
        if (opening) scheduleFolderScan();
        if (resume && frames_ && !closing_) beginPlayback();
        else startScrubMix(position_);
    }

    void seek(int frame) {
        if (closing_ || !frames_) return;
        setSkimFrame(std::nullopt);
        const auto next = std::clamp(frame, 0, frames_ - 1);
        const bool wasPlaying = playbackWanted_;
        if (wasPlaying) pausePlayback(false);
        if (next == position_ && !wasPlaying) return;
        setPosition(next);
        requestStill();
    }

    void setPosition(int frame) {
        position_ = frame;
        timeline_->setPosition(position_);
        positionLabel_->setText(tr("%1 s  /  Frame %2").arg(position_ / fps_, 0, 'f', 3).arg(position_));
        updatePlayheadActions();
    }

    void requestStill() {
        ++requested_;
        seekTimer_.stop();
        if (showCachedFrame(position_)) return;
        previewState_->setText(tr("Rendering..."));
        if (previewJob_.state() == QProcess::NotRunning) seekTimer_.start(0);
    }

    void setSkimFrame(std::optional<int> frame) {
        if (frame && (!skimmingAction_->isChecked() || closing_ || playbackWanted_ || checkingStartupPreview_
                      || load_.state() != QProcess::NotRunning)) return;
        if (frame == skimFrame_) return;
        skimFrame_ = frame;
        timeline_->setSkimPosition(frame);
        if (frame) {
            if (showCachedFrame(*frame)) seekTimer_.stop();
            else if (!seekTimer_.isActive() && previewJob_.state() == QProcess::NotRunning) seekTimer_.start(45);
            auditionTimeline(*frame);
        } else if (!closing_ && frames_) {
            clearScrubAudition();
            requestStill();
        }
    }

    bool canScrubAudio() const {
        return audioScrubAction_->isChecked() && projectHasScrubAudio_ && frames_ && fps_ > 0
            && !closing_ && !playbackWanted_ && !checkingStartupPreview_ && load_.state() == QProcess::NotRunning;
    }

    int scrubBlockStart(int frame) const {
        const int block = std::max(1, qRound(12 * fps_));
        return frame / block * block;
    }

    void clearScrubAudition() {
        scrubTarget_.reset();
        lastScrubFrame_.reset();
        audioScrubber_.silence();
    }

    void resetScrubMix() {
        ++scrubMixGeneration_;
        clearScrubAudition();
        scrubMix_.clear();
        failedScrubMix_.reset();
        if (scrubMixJob_.state() != QProcess::NotRunning) scrubMixJob_.kill();
        if (closing_ || !audioScrubAction_->isChecked()) audioScrubber_.stop();
    }

    void startScrubMix(int frame) {
        if (!canScrubAudio() || frame < 0 || frame >= frames_ || !previewDir_.isValid()
            || scrubMixJob_.state() != QProcess::NotRunning || !audioScrubber_.start()) return;
        const int start = scrubBlockStart(frame);
        if (failedScrubMix_ == start || std::any_of(scrubMix_.cbegin(), scrubMix_.cend(),
            [start](const auto &block) { return block.start == start; })) return;
        // Overlap the next block by a snippet so a short audition can cross the boundary.
        const int length = std::max(1, qRound(12 * fps_)) + int(std::ceil(ScrubSnippetSeconds * fps_));
        const int end = start + std::min(length, frames_ - start);
        const auto file = previewDir_.filePath(QString("scrub-%1-%2.pcm").arg(scrubMixGeneration_).arg(start));
        renderingScrubMix_ = ScrubMixRequest{scrubMixGeneration_, start, file};
        run(scrubMixJob_, {room_, "--audio-scrub-preview", "--render", file,
                           "--export-range", QString::number(start), QString::number(end),
                           "--melt", melt_, "--ffmpeg", ffmpeg_, "--ffprobe", ffprobe_});
    }

    void auditionTimeline(int frame) {
        if (!canScrubAudio() || !audioScrubber_.start()) return;
        scrubTarget_ = frame;
        if (lastScrubFrame_ == frame) return;
        const int start = scrubBlockStart(frame);
        const auto block = std::find_if(scrubMix_.cbegin(), scrubMix_.cend(),
            [start](const auto &cached) { return cached.start == start; });
        if (block == scrubMix_.cend()) {
            audioScrubber_.silence();
            lastScrubFrame_.reset();
            startScrubMix(frame);
            return;
        }
        lastScrubFrame_ = frame;
        audioScrubber_.audition(block->pcm, qRound64(double(frame - start) * ScrubSampleRate / fps_));
        startScrubMix(int(std::min<qint64>(qint64(frame) + qRound(2 * fps_), frames_ - 1)));
    }

    void finishScrubMix(bool ok) {
        const auto rendered = std::exchange(renderingScrubMix_, {});
        scrubMixJob_.readAllStandardOutput();
        scrubMixJob_.readAllStandardError();
        if (!rendered) return;
        if (rendered->generation == scrubMixGeneration_ && !closing_) {
            QFile file(rendered->file);
            if (ok && file.open(QIODevice::ReadOnly) && file.size() > 0 && file.size() % 4 == 0) {
                if (scrubMix_.size() == 3) scrubMix_.pop_front();
                scrubMix_.push_back({rendered->start, file.readAll()});
            } else {
                failedScrubMix_ = rendered->start;
            }
        }
        QFile::remove(rendered->file);
        if (scrubTarget_) auditionTimeline(*scrubTarget_);
        else if (rendered->generation != scrubMixGeneration_) startScrubMix(position_);
        operationFinished();
    }

    QString previewFile() const { return previewDir_.filePath("preview.png"); }

    bool showCachedFrame(int frame) {
        const auto *image = previewFrames_.object(frame);
        if (!image) return false;
        previewState_->clear();
        preview_->showFrame(*image);
        finishStartupPreviewCheck();
        return true;
    }

    bool finishStartupPreviewCheck(const QString &error = {}) {
        if (!std::exchange(checkingStartupPreview_, false)) return false;
        startupPreviewVerified_ = error.isEmpty();
        if (!startupPreviewVerified_) qCritical("%s", qPrintable(error));
        QTimer::singleShot(0, this, [this] { close(); });
        return true;
    }

    void renderFrame() {
        if (closing_ || playbackWanted_ || !frames_ || previewJob_.state() != QProcess::NotRunning) return;
        const int frame = skimFrame_.value_or(position_);
        if (showCachedFrame(frame)) return;
        if (!previewDir_.isValid()) {
            previewState_->clear();
            const auto error = tr("Could not create a temporary directory for previews.");
            preview_->showFrame({}, error);
            finishStartupPreviewCheck(error);
            return;
        }
        QFile::remove(previewFile());
        rendering_ = requested_;
        renderingGeneration_ = projectGeneration_;
        renderingFrame_ = frame;
        renderingSkim_ = skimFrame_.has_value();
        run(previewJob_, {room_, "--render", previewFile(), "--frame", QString::number(frame),
                          "--desktop-preview", "--melt", melt_, "--ffmpeg", ffmpeg_, "--ffprobe", ffprobe_});
    }

    void finishPreview(bool ok) {
        if (!closing_ && renderingGeneration_ == projectGeneration_ && ok) {
            QPixmap pixmap;
            QFile rendered(previewFile());
            if (rendered.open(QIODevice::ReadOnly) && pixmap.loadFromData(rendered.readAll(), "PNG")) {
                const int cost = std::max(1, (pixmap.width() * pixmap.height() * 4 + 1023) / 1024);
                previewFrames_.insert(renderingFrame_, new QPixmap(std::move(pixmap)), cost);
            }
        }
        if (!closing_ && !playbackWanted_ && frames_) {
            const int frame = skimFrame_.value_or(position_);
            if (showCachedFrame(frame)) {
                seekTimer_.stop();
            } else if (renderingGeneration_ == projectGeneration_ && rendering_ == requested_ && renderingFrame_ == frame) {
                previewState_->clear();
                const auto error = ok ? tr("Could not decode the preview image.") : backendError(previewJob_);
                preview_->showFrame({}, error);
                finishStartupPreviewCheck(error);
            } else {
                if (renderingGeneration_ == projectGeneration_ && rendering_ == requested_ && renderingSkim_ && skimFrame_)
                    showCachedFrame(renderingFrame_);
                seekTimer_.start(0);
            }
        }
        operationFinished();
    }

    void measureMixLoudness(bool rangeOnly) {
        if (!exportButton_->isEnabled() || (rangeOnly && !hasRange())) return;
        QStringList arguments{room_, "--measure-loudness", "--melt", melt_, "--ffmpeg", ffmpeg_};
        if (rangeOnly)
            arguments << "--export-range" << QString::number(rangeStart()) << QString::number(rangeEnd());
        measuringLoudness_ = true;
        statusBar()->showMessage(rangeOnly ? tr("Measuring marked range...") : tr("Measuring mix loudness..."));
        run(exportJob_, arguments);
        updateActions();
    }


    void requestWaveforms() {
        if (closing_ || room_.isEmpty() || waveformJob_.state() != QProcess::NotRunning) return;
        waveformBatch_ = timeline_->missingWaveforms();
        if (waveformBatch_.isEmpty()) return;
        QStringList arguments{room_, "--waveforms", "--ffmpeg", ffmpeg_};
        for (const auto &request : waveformBatch_) arguments << "--waveform-clip" << request.first;
        run(waveformJob_, arguments);
    }

    void finishWaveforms(bool ok) {
        const auto data = waveformJob_.readAllStandardOutput();
        waveformJob_.readAllStandardError();
        if (closing_) return;
        const auto peaks = ok ? QJsonDocument::fromJson(data).object() : QJsonObject{};
        timeline_->receiveWaveforms(std::exchange(waveformBatch_, {}), peaks);
        if (ok) QTimer::singleShot(0, this, [this] { requestWaveforms(); });
    }

    void finishMeasurement(bool ok) {
        const auto report = QJsonDocument::fromJson(exportJob_.readAllStandardOutput()).object();
        measuringLoudness_ = false;
        if (closing_) {
            operationFinished();
            return;
        }
        if (!ok || !report.contains("lufs")) {
            const auto error = ok ? tr("The audio meter did not return a result.") : backendError(exportJob_);
            statusBar()->showMessage(tr("Loudness measurement failed"), 6000);
            operationFinished();
            QMessageBox::warning(this, tr("Could not measure loudness"), error);
            return;
        }
        const auto number = [&](const QString &key, const QString &unit, const QString &empty) {
            const auto value = report.value(key);
            return value.isDouble() ? tr("%1 %2").arg(value.toDouble(), 0, 'f', 1).arg(unit) : empty;
        };
        const QStringList readings{
            tr("Integrated loudness  %1").arg(number("lufs", "LUFS", tr("Below measurement range"))),
            tr("Sample peak  %1").arg(number("peakDB", "dBFS", tr("Silent"))),
            tr("True peak  %1").arg(number("truePeakDB", "dBTP", tr("Silent")))};
        statusBar()->clearMessage();
        operationFinished();
        QMessageBox result(QMessageBox::Information, tr("Mix loudness"), readings.join("\n"), QMessageBox::Ok, this);
        result.setObjectName("mixLoudnessResult");
        result.setTextFormat(Qt::PlainText);
        result.exec();
    }

    void finishExport(bool ok) {
        if (measuringLoudness_) {
            finishMeasurement(ok);
            startNextExport();
            return;
        }
        if (!activeExport_) {
            operationFinished();
            return;
        }
        auto job = std::move(*activeExport_);
        activeExport_.reset();
        if (ok && job.fromMcp) {
            const auto details = QJsonDocument::fromJson(exportJob_.readAllStandardOutput()).object();
            for (auto field = details.constBegin(); field != details.constEnd(); ++field)
                job.report.insert(field.key(), field.value());
        }
        job.report.insert("status", ok ? "done" : "failed");
        const auto error = ok ? QString{} : backendError(exportJob_);
        if (!ok) job.report.insert("error", error);
        exportHistory_.prepend(job.report);
        if (exportHistory_.size() > 32) exportHistory_.removeLast();
        if (job.waitReply) {
            if (ok) job.waitReply({{"result", job.report}});
            else job.waitReply({{"error", error}});
        }
        if (!closing_) {
            statusBar()->showMessage(ok ? tr("Exported %1").arg(QDir::toNativeSeparators(job.report.value("file").toString()))
                                        : tr("Export failed"), 6000);
        }
        startNextExport();
        operationFinished();
        if (!closing_ && !ok && !job.fromMcp) QMessageBox::warning(this, tr("Could not export"), error);
    }

    void updateStereoMeter() {
        const auto index = player_.position() / meterIntervalMs_;
        if (!playingVideo_ || index < 0 || index >= stereoPeaks_.size()) {
            stereoMeter_->setLevels();
            return;
        }
        const auto peak = stereoPeaks_.at(index).toArray();
        stereoMeter_->setLevels(peak.at(0).toInt(-600), peak.at(1).toInt(-600));
    }

    void connectPlayback() {
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
        // Leave the video clock independent of audio when no output device is available.
        player_.setAudioOutput(QMediaDevices::defaultAudioOutput().isNull() ? nullptr : &audioOutput_);
        connect(&player_, &QMediaPlayer::errorOccurred, this, [this](QMediaPlayer::Error, const QString &error) {
            if (playbackWanted_) playbackFailed(error);
        });
#else
        player_.setNotifyInterval(33);
        connect(&player_, qOverload<QMediaPlayer::Error>(&QMediaPlayer::error), this,
                [this](QMediaPlayer::Error) {
            if (playbackWanted_) playbackFailed(player_.errorString());
        });
#endif
        connect(&player_, &QMediaPlayer::positionChanged, this, [this](qint64 milliseconds) {
            if (playingVideo_) {
                const auto span = playbackSpan();
                setPosition(std::clamp(span.start + int(milliseconds * fps_ / 1000), span.start, span.end - 1));
            }
        });
        connect(&player_, &QMediaPlayer::mediaStatusChanged, this, [this](QMediaPlayer::MediaStatus status) {
            if (!playbackWanted_) return;
            if (status == QMediaPlayer::EndOfMedia && playingVideo_) {
                const auto span = playbackSpan();
                if (loopAction_->isChecked()) {
                    playingVideo_ = false;
                    setPosition(span.start);
                    QTimer::singleShot(0, this, [this] { startVideoIfReady(); });
                } else {
                    setPosition(span.end - 1);
                    pausePlayback();
                }
            } else {
                startVideoIfReady();
            }
        });
    }

    void togglePlayback() {
        if (!playButton_->isEnabled()) return;
        if (playbackWanted_) {
            pausePlayback();
            return;
        }
        beginPlayback();
    }

    void beginPlayback() {
        if (skimFrame_ && playFromSkimAction_->isChecked()) setPosition(*skimFrame_);
        setSkimFrame(std::nullopt);
        clearScrubAudition();
        audioScrubber_.stop();
        const auto span = playbackSpan();
        if (position_ < span.start || position_ >= span.end - 1) setPosition(span.start);
        playbackTarget_ = playbackFile();
        seekTimer_.stop();
        playbackWanted_ = true;
        previewState_->setText(tr("Preparing playback…"));
        updateActions();
        preparePlayback();
    }

    PlaybackSpan playbackSpan() const {
        return loopAction_->isChecked() && hasRange() ? PlaybackSpan{rangeStart(), rangeEnd()}
                                                       : PlaybackSpan{0, frames_};
    }

    QString playbackFile() const {
        const auto span = playbackSpan();
        return previewDir_.filePath(QString("playback-%1-%2-%3.mp4")
                                    .arg(projectGeneration_).arg(span.start).arg(span.end));
    }

    void refreshPlaybackSpan() {
        if (!playbackWanted_ || playbackTarget_ == playbackFile()) return;
        pausePlayback(false);
        beginPlayback();
    }

    void preparePlayback() {
        if (!previewDir_.isValid()) {
            playbackFailed(tr("Could not create a temporary directory for playback."));
            return;
        }
        const auto file = playbackFile();
        if (playbackSource_ != file && !playbackSource_.isEmpty()) {
            playbackSource_.clear();
            setPlaybackSource(QUrl{});
        }
        if (cachedPlaybackFile_ != file && !cachedPlaybackFile_.isEmpty()) {
            QFile::remove(std::exchange(cachedPlaybackFile_, {}));
            stereoPeaks_ = {};
        }
        if (QFile::exists(file)) {
            cachedPlaybackFile_ = file;
            if (playbackSource_ != file) {
                playbackSource_ = file;
                setPlaybackSource(QUrl::fromLocalFile(file));
            }
            startVideoIfReady();
        } else if (playbackJob_.state() == QProcess::NotRunning) {
            renderingPlaybackFile_ = file;
            QStringList arguments{room_, "--playback-preview", "--playback-levels", "--render", file,
                                  "--melt", melt_, "--ffmpeg", ffmpeg_, "--ffprobe", ffprobe_};
            const auto span = playbackSpan();
            if (span.start > 0 || span.end < frames_) {
                arguments << "--export-range" << QString::number(span.start) << QString::number(span.end);
            }
            run(playbackJob_, arguments);
        }
    }

    void setPlaybackSource(const QUrl &url) {
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
        player_.setSource(url);
#else
        player_.setMedia(url);
#endif
    }

    void startVideoIfReady() {
        if (!playbackWanted_ || playingVideo_ || playbackSource_.isEmpty()) return;
        const auto status = player_.mediaStatus();
        if (status != QMediaPlayer::LoadedMedia && status != QMediaPlayer::BufferedMedia
            && status != QMediaPlayer::EndOfMedia) return;
        playingVideo_ = true;
        previewStack_->setCurrentIndex(1);
        previewState_->clear();
        updateActions();
        // Round up to the first millisecond in the selected frame of the playback file.
        const auto offset = position_ - playbackSpan().start;
        player_.setPosition(qint64(std::ceil(offset * 1000.0 / fps_)));
        if (playbackWanted_) {
            player_.play();
            updateStereoMeter();
            levelTimer_.start();
        }
    }

    void pausePlayback(bool showStill = true) {
        if (!playbackWanted_) return;
        playbackWanted_ = false;
        playbackTarget_.clear();
        playingVideo_ = false;
        levelTimer_.stop();
        stereoMeter_->setLevels();
        player_.pause();
        previewStack_->setCurrentWidget(preview_);
        previewState_->clear();
        if (showStill && frames_) {
            requestStill();
            startScrubMix(position_);
        }
        updateActions();
    }

    void resetPlayback() {
        setSkimFrame(std::nullopt);
        resetScrubMix();
        pausePlayback(false);
        player_.stop();
        ++projectGeneration_;
        previewFrames_.clear();
        stereoPeaks_ = {};
        playbackSource_.clear();
        setPlaybackSource(QUrl{});
        if (!cachedPlaybackFile_.isEmpty()) QFile::remove(std::exchange(cachedPlaybackFile_, {}));
    }

    void playbackFailed(const QString &error) {
        pausePlayback();
        playbackSource_.clear();
        QTimer::singleShot(0, this, [this] {
            if (!playbackWanted_ && playbackSource_.isEmpty()) setPlaybackSource(QUrl{});
        });
        statusBar()->showMessage(tr("Could not play timeline: %1").arg(error), 7000);
    }

    void finishPlaybackPreview(bool ok) {
        const auto file = std::exchange(renderingPlaybackFile_, {});
        const auto report = QJsonDocument::fromJson(playbackJob_.readAllStandardOutput()).object();
        if (!closing_ && file == playbackFile()) {
            if (ok) {
                cachedPlaybackFile_ = file;
                meterIntervalMs_ = std::max(1, report.value("intervalMs").toInt(40));
                stereoPeaks_ = report.value("peaks").toArray();
                if (playbackWanted_) preparePlayback();
            } else if (playbackWanted_) {
                playbackFailed(backendError(playbackJob_));
            }
        } else {
            if (!file.isEmpty()) QFile::remove(file);
            if (playbackWanted_ && !closing_) preparePlayback();
        }
        operationFinished();
    }

    int rangeStart() const { return std::max(0, in_); }
    int rangeEnd() const { return out_ < 0 ? frames_ : out_; }
    bool hasRange() const { return (in_ >= 0 || out_ >= 0) && rangeStart() < rangeEnd(); }

    void setMarkedRange(int first, int last, bool undoable = false) {
        if (first == in_ && last == out_) return;
        if (undoable) {
            undo_.push_back({room_, position_, in_, out_});
            redo_.clear();
        }
        in_ = first;
        out_ = last;
        ++mcpRevisionNumber_;
        showRange();
    }

    void markIn() {
        if (rangeButton_->isEnabled()) setMarkedRange(position_, out_ > position_ ? out_ : -1);
    }

    void markOut() {
        if (rangeButton_->isEnabled()) setMarkedRange(in_ < position_ ? in_ : -1, position_);
    }

    void showRange() {
        timeline_->setRange(in_, out_);
        rangeLabel_->setText(hasRange() ? tr("%1 – %2 s").arg(rangeStart() / fps_, 0, 'f', 2)
                                                        .arg(rangeEnd() / fps_, 0, 'f', 2)
                                        : QString{});
        updateActions();
        refreshPlaybackSpan();
    }

    bool busy() const {
        return load_.state() != QProcess::NotRunning || previewJob_.state() != QProcess::NotRunning
            || exportJob_.state() != QProcess::NotRunning || !exportQueue_.empty() || playbackJob_.state() != QProcess::NotRunning
            || scrubMixJob_.state() != QProcess::NotRunning
            || mcpPreviewJob_.state() != QProcess::NotRunning || mediaIndexJob_.state() != QProcess::NotRunning
            || folderScanJob_.state() != QProcess::NotRunning || mcpAnalysisJob_.state() != QProcess::NotRunning;
    }

    void updatePlayheadActions() {
        splitButton_->setEnabled(openButton_->isEnabled() && !room_.isEmpty() && position_ > 0);
        trimButton_->setEnabled(splitButton_->isEnabled() && timeline_->canEditSelection());
        const auto *video = timeline_->selectedClipOfKind(true);
        freezeAction_->setEnabled(openButton_->isEnabled() && video && video->kind == "video" && !video->frozen
                                  && position_ >= video->start && position_ < video->end);
        const bool ripple = openButton_->isEnabled() && timeline_->canRippleTrim(position_);
        rippleHeadAction_->setEnabled(ripple);
        rippleTailAction_->setEnabled(ripple);
        editCaptionAction_->setEnabled(openButton_->isEnabled() && captionAtPlayhead());
    }

    void updateActions() {
        openButton_->setEnabled(!closing_ && load_.state() == QProcess::NotRunning);
        newButton_->setEnabled(openButton_->isEnabled());
        saveAction_->setEnabled(openButton_->isEnabled() && isDirty());
        saveAsAction_->setEnabled(openButton_->isEnabled() && !document_.isEmpty());
        const auto name = QFileInfo(document_).fileName();
        if (!name.isEmpty()) {
            projectName_->setText(name + (isDirty() ? " *" : ""));
            projectName_->setToolTip(document_);
        }
        undoAction_->setEnabled(openButton_->isEnabled() && !undo_.empty());
        redoAction_->setEnabled(openButton_->isEnabled() && !redo_.empty());
        playButton_->setEnabled(openButton_->isEnabled() && frames_ > 0);
        playButton_->setText(playingVideo_ ? tr("Pause") : playbackWanted_ ? tr("Cancel") : tr("Play"));
        importButton_->setEnabled(openButton_->isEnabled() && !room_.isEmpty());
        importLibraryAction_->setEnabled(importButton_->isEnabled());
        linkFolderAction_->setEnabled(importButton_->isEnabled());
        refreshFoldersAction_->setEnabled(importButton_->isEnabled() && folderCount_ > 0);
        deleteButton_->setEnabled(openButton_->isEnabled() && timeline_->canEditSelection());
        moveAction_->setEnabled(deleteButton_->isEnabled());
        duplicateAction_->setEnabled(moveAction_->isEnabled() && !timeline_->hasMultipleClipGroups());
        closeGapsAction_->setEnabled(openButton_->isEnabled() && timeline_->canCloseAllGaps());
        const auto *source = selectedSourceClip();
        speedAction_->setEnabled(deleteButton_->isEnabled() && source);
        speedRampAction_->setEnabled(speedAction_->isEnabled());
        attachTranscriptAction_->setEnabled(speedAction_->isEnabled() && (source->kind == "audio" || source->linked));
        transcribeAction_->setEnabled(attachTranscriptAction_->isEnabled() && !source->offline);
        findTranscriptAction_->setEnabled(openButton_->isEnabled() && !room_.isEmpty());
        findSceneAction_->setEnabled(findTranscriptAction_->isEnabled());
        placeSourceAction_->setEnabled(openButton_->isEnabled() && mediaList_->currentItem());
        magicPlanAction_->setEnabled(findTranscriptAction_->isEnabled());
        describeEditAction_->setEnabled(magicPlanAction_->isEnabled());
        bool hasPicture = false;
        for (int row = 0; row < mediaList_->count() && !hasPicture; ++row) {
            const auto *item = mediaList_->item(row);
            const auto kind = item->data(AssetKindRole).toString();
            hasPicture = (kind == "video" || kind == "image") && !item->data(AssetOfflineRole).toBool();
        }
        autoCutAction_->setEnabled(magicPlanAction_->isEnabled() && hasPicture);
        showCaptionsAction_->setEnabled(openButton_->isEnabled() && captionsVisible_.has_value());
        showCaptionsAction_->setChecked(captionsVisible_.value_or(false));
        captionStyleAction_->setEnabled(showCaptionsAction_->isEnabled());
        reverseAction_->setEnabled(speedAction_->isEnabled());
        reverseAction_->setText(source && source->reversed ? tr("Play clip forward") : tr("Reverse clip"));
        updatePlayheadActions();
        cutAction_->setEnabled(deleteButton_->isEnabled());
        copyAction_->setEnabled(deleteButton_->isEnabled());
        pasteAction_->setEnabled(saveAsAction_->isEnabled() && !clipboard_.clips.isEmpty());
        const auto &selectionTracks = timeline_->tracks();
        selectAllClipsAction_->setEnabled(openButton_->isEnabled() && std::any_of(selectionTracks.begin(),
            selectionTracks.end(), [](const auto &track) { return !track.locked && !track.clips.empty(); }));
        clipGainAction_->setEnabled(deleteButton_->isEnabled() && timeline_->selectedClipOfKind(false));
        voiceIsolationAction_->setEnabled(deleteButton_->isEnabled() && editableVoiceClip());
        addSolidAction_->setEnabled(saveAsAction_->isEnabled());
        addTitleAction_->setEnabled(saveAsAction_->isEnabled());
        const auto *visual = timeline_->selectedClipOfKind(true);
        editTitleAction_->setEnabled(deleteButton_->isEnabled() && visual && visual->kind == "text");
        framingAction_->setEnabled(deleteButton_->isEnabled() && visual
                                   && (visual->kind == "video" || visual->kind == "solid" || visual->kind == "image"));
        zoomAction_->setEnabled(framingAction_->isEnabled());
        xMoveAction_->setEnabled(framingAction_->isEnabled());
        yMoveAction_->setEnabled(framingAction_->isEnabled());
        transitionAction_->setEnabled(deleteButton_->isEnabled() && visual
                                      && (visual->canTransition || !visual->transition.isEmpty()));
        gradeAction_->setEnabled(deleteButton_->isEnabled() && visual);
        sourceColorAction_->setEnabled(gradeAction_->isEnabled() && visual->kind == "video");
        const bool colorGradeClip = gradeAction_->isEnabled() && (visual->kind == "video" || visual->kind == "image");
        hueSaturationAction_->setEnabled(colorGradeClip);
        copyGradeAction_->setEnabled(colorGradeClip);
        pasteGradeAction_->setEnabled(colorGradeClip && !gradeClipboard_.clip.isEmpty());
        levelsAction_->setEnabled(hueSaturationAction_->isEnabled());
        greenScreenAction_->setEnabled(framingAction_->isEnabled());
        maskAction_->setEnabled(framingAction_->isEnabled());
        dropShadowAction_->setEnabled(framingAction_->isEnabled());
        const auto *audio = timeline_->selectedClipOfKind(false);
        detachAudioAction_->setEnabled(deleteButton_->isEnabled()
                                       && ((audio && audio->linked) || (visual && visual->linked)));
        audioFadesAction_->setEnabled(clipGainAction_->isEnabled());
        videoFadesAction_->setEnabled(deleteButton_->isEnabled() && timeline_->selectedClipOfKind(true));
        sequenceAction_->setEnabled(saveAsAction_->isEnabled());
        sequenceColorAction_->setEnabled(sequenceAction_->isEnabled());
        const auto *matched = timeline_->selectedClipOfKind(true, true);
        matchSequenceAction_->setEnabled(sequenceAction_->isEnabled() && matched && matched->canMatchSequence);
        addMarkerAction_->setEnabled(saveAsAction_->isEnabled());
        const auto *music = timeline_->selectedClipOfKind(false, true);
        beatMarkersAction_->setEnabled(addMarkerAction_->isEnabled() && music && !music->offline);
        const auto &tracks = timeline_->tracks();
        alignMusicAction_->setEnabled(beatMarkersAction_->isEnabled()
                                      && std::any_of(tracks.begin(), tracks.end(), canAlignMusicOnTrack));
        clearMarkerAction_->setEnabled(addMarkerAction_->isEnabled() && !markers_.empty());
        markerList_->setEnabled(clearMarkerAction_->isEnabled());
        addVideoTrack_->setEnabled(saveAsAction_->isEnabled());
        addAudioTrack_->setEnabled(saveAsAction_->isEnabled());
        exportButton_->setEnabled(openButton_->isEnabled() && frames_ > 0
                                 && exportJob_.state() == QProcess::NotRunning && exportQueue_.empty());
        rangeButton_->setEnabled(openButton_->isEnabled() && frames_ > 0);
        clearRange_->setEnabled(in_ >= 0 || out_ >= 0);
        rangeVideo_->setEnabled(hasRange());
        rangeAudio_->setEnabled(hasRange());
        rangeLoudness_->setEnabled(hasRange());
    }

    void operationFinished() {
        updateActions();
        if ((closing_ && !busy()) || (closeAfterLoad_ && load_.state() == QProcess::NotRunning)) {
            closeAfterLoad_ = false;
            QTimer::singleShot(0, this, [this] { close(); });
        }
    }

    QString python_;
    QString melt_;
    QString ffprobe_;
    QString ffmpeg_;
    bool checkingStartupPreview_ = false;
    bool startupPreviewVerified_ = false;
    QString room_;
    QString document_;
    QString documentHash_;
    std::optional<bool> captionsVisible_;
    QJsonObject captionStyle_;
    std::vector<CaptionCue> captionCues_;
    QString pendingDocument_;
    QStringList pendingImport_;
    bool libraryImport_ = false;
    bool folderImport_ = false;
    QString opening_;
    QTemporaryDir workspace_;
    quint64 revisionNumber_ = 0;
    struct QueuedExport {
        QJsonObject report;
        QStringList arguments;
        bool fromMcp;
        LocalMcpEndpoint::Reply waitReply;
    };
    quint64 exportSerial_ = 0;
    std::optional<QueuedExport> activeExport_;
    std::deque<QueuedExport> exportQueue_;
    QJsonArray exportHistory_;
    QString exportShape_ = "original";
    int exportSize_ = 0;
    QPointF exportCenter_{0.5, 0.5};
    bool measuringLoudness_ = false;
    QTemporaryDir previewDir_;
    QProcess load_;
    QProcess previewJob_;
    QProcess exportJob_;
    QProcess playbackJob_;
    QProcess scrubMixJob_;
    struct ScrubMixBlock {
        int start;
        QByteArray pcm;
    };
    struct ScrubMixRequest {
        quint64 generation;
        int start;
        QString file;
    };
    std::deque<ScrubMixBlock> scrubMix_;
    std::optional<ScrubMixRequest> renderingScrubMix_;
    std::optional<int> failedScrubMix_;
    std::optional<int> scrubTarget_;
    std::optional<int> lastScrubFrame_;
    quint64 scrubMixGeneration_ = 0;
    bool projectHasScrubAudio_ = false;
    AudioScrubber audioScrubber_;
    QProcess waveformJob_;
    QProcess mediaIndexJob_;
    QProcess folderScanJob_;
    QTimer folderScanTimer_;
    QString folderScanRoom_;
    QString folderScanTarget_;
    std::unique_ptr<QTemporaryFile> folderScanActive_;
    QTimer mediaIndexTimer_;
    enum class MediaIndexKind { Speech, Scenes };
    MediaIndexKind mediaIndexKind_ = MediaIndexKind::Speech;
    bool transcriptIndexRequested_ = false;
    bool sceneIndexRequested_ = false;
    quint64 mediaIndexDocument_ = 0;
    QStringList mediaIndexSources_;
    std::unique_ptr<QTemporaryFile> mediaIndexFile_;
    QList<QPair<QString, QString>> waveformBatch_;
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    QAudioOutput audioOutput_;
#endif
    QMediaPlayer player_;
    QString playbackSource_;
    QString playbackTarget_;
    QString cachedPlaybackFile_;
    QString renderingPlaybackFile_;
    quint64 projectGeneration_ = 0;
    bool playbackWanted_ = false;
    bool resumeAfterEdit_ = false;
    bool playingVideo_ = false;
    QTimer seekTimer_;
    QTimer levelTimer_;
    int meterIntervalMs_ = 40;
    QJsonArray stereoPeaks_;
    int in_ = -1;
    int out_ = -1;
    int openingFrame_ = 0;
    int position_ = 0;
    int frames_ = 0;
    int folderCount_ = 0;
    double fps_ = 0;
    QSize frameSize_;
    QString frameRate_;
    bool hdrSequence_ = false;
    quint64 requested_ = 0;
    quint64 rendering_ = 0;
    quint64 renderingGeneration_ = 0;
    int renderingFrame_ = -1;
    bool renderingSkim_ = false;
    QCache<int, QPixmap> previewFrames_{64 * 1024};
    std::optional<int> skimFrame_;
    bool closing_ = false;
    bool closeAfterLoad_ = false;
    std::function<void()> afterSave_;
    std::vector<ShortcutBinding> shortcuts_;
    Revision saved_;
    LoadMode loadMode_ = LoadMode::Open;
    Revision previous_;
    std::vector<Revision> undo_;
    std::vector<Revision> redo_;
    QAction *saveAction_;
    QAction *saveAsAction_;
    QAction *undoAction_;
    QAction *redoAction_;
    struct Clipboard {
        QString room;
        QStringList clips;
        quint64 document = 0;
    };
    Clipboard clipboard_;
    struct {
        QString room;
        QString clip;
    } gradeClipboard_;
    std::unique_ptr<QTemporaryFile> selectionFile_;
    quint64 documentSerial_ = 0;
    QAction *cutAction_;
    QAction *copyAction_;
    QAction *pasteAction_;
    QAction *selectAllClipsAction_;
    QAction *moveAction_;
    QAction *duplicateAction_;
    QAction *clipGainAction_;
    QAction *voiceIsolationAction_;
    QAction *detachAudioAction_;
    QAction *freezeAction_;
    QAction *speedAction_;
    QAction *speedRampAction_;
    QAction *attachTranscriptAction_;
    QAction *transcribeAction_;
    QAction *findTranscriptAction_;
    QAction *findSceneAction_;
    QAction *placeSourceAction_;
    QAction *importLibraryAction_;
    QAction *linkFolderAction_;
    QAction *refreshFoldersAction_;
    QAction *describeEditAction_;
    QAction *autoCutAction_;
    QAction *magicPlanAction_;
    QAction *enableMcpAction_;
    QAction *copyMcpEndpointAction_;
    LocalMcpEndpoint mcp_;
    const QString mcpSession_ = QUuid::createUuid().toString(QUuid::WithoutBraces);
    quint64 mcpRevisionNumber_ = 0;
    QProcess mcpPreviewJob_;
    QProcess mcpAnalysisJob_;
    std::optional<bool> mcpCutPreview_;
    std::unique_ptr<QTemporaryFile> mcpCutOptions_;
    std::unique_ptr<QTemporaryFile> mcpTranscriptActive_;
    std::unique_ptr<QTemporaryDir> mcpFrameFiles_;
    QJsonObject mcpFrameInfo_;
    bool mcpSourceSheet_ = false;
    LocalMcpEndpoint::Reply mcpAnalysisReply_;
    QString mcpAnalysisRevision_;
    LocalMcpEndpoint::Reply mcpPreviewReply_;
    QString mcpPreviewRevision_;
    QString mcpPreviewFile_;
    LocalMcpEndpoint::Reply mcpLoadReply_;
    QString activePlanFile_;
    QAction *showCaptionsAction_;
    QAction *captionStyleAction_;
    QAction *editCaptionAction_;
    QAction *reverseAction_;
    QAction *framingAction_;
    QAction *zoomAction_;
    QAction *xMoveAction_;
    QAction *yMoveAction_;
    QAction *transitionAction_;
    QAction *gradeAction_;
    QAction *sourceColorAction_;
    QAction *copyGradeAction_;
    QAction *pasteGradeAction_;
    QAction *hueSaturationAction_;
    QAction *levelsAction_;
    QAction *greenScreenAction_;
    QAction *maskAction_;
    QAction *dropShadowAction_;
    QAction *closeGapsAction_;
    QAction *rippleHeadAction_;
    QAction *rippleTailAction_;
    QAction *stickyEdgesAction_;
    QAction *snappingAction_;
    QAction *timelineZoomIn_;
    QAction *timelineZoomOut_;
    QAction *timelineZoomFit_;
    QAction *skimmingAction_;
    QAction *audioScrubAction_;
    QAction *playFromSkimAction_;
    QAction *addSolidAction_;
    QAction *addTitleAction_;
    QAction *editTitleAction_;
    QAction *audioFadesAction_;
    QAction *videoFadesAction_;
    QAction *sequenceAction_;
    QAction *sequenceColorAction_;
    QAction *matchSequenceAction_;
    QAction *addMarkerAction_;
    QAction *beatMarkersAction_;
    QAction *alignMusicAction_;
    QAction *clearMarkerAction_;
    QMenu *markerList_;
    std::vector<TimelineMarker> markers_;
    QAction *addVideoTrack_;
    QAction *addAudioTrack_;
    QLabel *projectName_;
    QLabel *positionLabel_;
    QLabel *previewState_;
    QLabel *rangeLabel_;
    QPushButton *rangeButton_;
    QAction *clearRange_;
    QAction *loopAction_;
    QAction *rangeVideo_;
    QAction *rangeAudio_;
    QAction *rangeLoudness_;
    QActionGroup *loudnessTargets_;
    QPushButton *newButton_;
    QPushButton *importButton_;
    QPushButton *openButton_;
    QPushButton *splitButton_;
    QPushButton *trimButton_;
    QPushButton *deleteButton_;
    QPushButton *exportButton_;
    QListWidget *mediaList_;
    Preview *preview_;
    QStackedWidget *previewStack_;
    QPushButton *playButton_;
    StereoMeter *stereoMeter_;
    TimelineView *timeline_;
};

QString bundledProgram(const QString &filename) {
#ifdef Q_OS_WIN
    const auto path = QDir(QCoreApplication::applicationDirPath()).filePath(filename);
    if (QFileInfo(path).isFile()) return path;
#else
    Q_UNUSED(filename);
#endif
    return {};
}

const char *Style = R"(
QMainWindow, QWidget { background: #141a24; color: #e3eaf5; }
QLabel { background: transparent; }
QLabel[section="true"] { color: #a6b2c5; font-weight: bold; }
QLabel#projectName { font-size: 15px; font-weight: bold; padding: 0 8px; }
QPushButton { min-height: 28px; padding: 0 12px; border: 1px solid #3b475f;
              border-radius: 5px; background: #252e3f; }
QPushButton:hover, QPushButton:focus { border-color: #a7bcff; }
QPushButton:disabled { color: #8591a5; border-color: #2b3649; background: #1c2431; }
QPushButton#exportProject:enabled { background: #a7bcff; color: #111938; border-color: #a7bcff; }
QListWidget, QScrollArea { border: 1px solid #2b3649; }
QListWidget::item { padding: 8px 9px; }
QListWidget::item:selected, QMenu::item:selected { background: #354e86; }
QScrollBar:vertical { background: #171d28; width: 8px; }
QScrollBar::handle:vertical { background: #45536e; min-height: 28px; border-radius: 4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
QSplitter::handle { background: #293446; }
QSplitter::handle:hover { background: #6a7eaa; }
QStatusBar { color: #a6b2c5; }
)";

} // namespace

int main(int argc, char **argv) {
    QApplication app(argc, argv);
    app.setOrganizationName("Editroom");
    app.setApplicationName("Editroom Desktop");
    app.setDesktopFileName("com.wonderassembly.Editroom");
    app.setStyle("Fusion");
    app.setStyleSheet(Style);

    auto python = bundledProgram("python.exe");
    if (python.isEmpty()) python = QStandardPaths::findExecutable("python3");
    if (python.isEmpty()) python = QStandardPaths::findExecutable("python");
    if (python.isEmpty()) python = "python3";
    QCommandLineParser parser;
    parser.setApplicationDescription("Editroom cross-platform media prototype");
    parser.addHelpOption();
    parser.addPositionalArgument("project", "An Editroom .room project to open.", "[project]");
    parser.addOption({"check-preview", "Open a nonempty project, render its first preview frame, and exit."});
    parser.addOption({"python", "Python executable for the media backend.", "path", python});
    auto melt = bundledProgram("melt.exe");
#ifdef EDITROOM_INSTALLED_MELT
    const auto packagedMelt = QDir(QCoreApplication::applicationDirPath())
        .filePath(QStringLiteral(EDITROOM_INSTALLED_MELT));
    if (QFileInfo(packagedMelt).isExecutable()) melt = packagedMelt;
#endif
    const auto ffprobe = bundledProgram("ffprobe.exe");
    const auto ffmpeg = bundledProgram("ffmpeg.exe");
    parser.addOption({"melt", "MLT melt executable.", "path", melt.isEmpty() ? QString("melt") : melt});
    parser.addOption({"ffprobe", "Media metadata executable.", "path", ffprobe.isEmpty() ? QString("ffprobe") : ffprobe});
    parser.addOption({"ffmpeg", "FFmpeg executable for measurement.", "path", ffmpeg.isEmpty() ? QString("ffmpeg") : ffmpeg});
    parser.process(app);

    const auto projects = parser.positionalArguments();
    const bool checkPreview = parser.isSet("check-preview");
    if (checkPreview && projects.size() != 1) {
        qCritical("--check-preview requires one .room project.");
        return 2;
    }
    EditorWindow window(parser.value("python"), parser.value("melt"), parser.value("ffprobe"), parser.value("ffmpeg"));
    window.show();
    if (checkPreview) window.checkStartupPreview(projects.constFirst());
    else if (!projects.isEmpty()) window.openRoom(projects.constFirst());
    const int exitCode = app.exec();
    return checkPreview && !window.startupPreviewVerified() && exitCode == 0 ? 1 : exitCode;
}
