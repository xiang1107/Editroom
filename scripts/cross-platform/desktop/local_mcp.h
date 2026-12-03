#pragma once

#include <QDir>
#include <QFile>
#include <QHostAddress>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLockFile>
#include <QObject>
#include <QPointer>
#include <QSaveFile>
#include <QTcpServer>
#include <QTcpSocket>
#include <QTimer>
#include <QUuid>

#include <functional>
#include <memory>

class LocalMcpEndpoint : public QObject {
public:
    struct Reply {
        QPointer<QTcpSocket> connection;
        std::function<void(const QJsonObject &)> send;

        explicit operator bool() const { return bool(send); }
        bool connected() const { return connection && connection->state() == QAbstractSocket::ConnectedState; }
        void operator()(const QJsonObject &payload) const { if (send) send(payload); }
    };
    using Dispatch = std::function<void(const QString &, const QJsonObject &, Reply)>;

    explicit LocalMcpEndpoint(QObject *parent = nullptr) : QObject(parent) {
        connect(&server_, &QTcpServer::newConnection, this, [this] {
            while (auto *socket = server_.nextPendingConnection()) accept(socket);
        });
    }

    ~LocalMcpEndpoint() override { stop(); }

    QString open(const QString &folder) {
        if (server_.isListening()) return {};
        if (folder.isEmpty() || !QDir().mkpath(folder)) return tr("Could not create the MCP connection folder.");
        const QDir directory(folder);
        auto lock = std::make_unique<QLockFile>(directory.filePath("connection.lock"));
        lock->setStaleLockTime(0);
        if (!lock->tryLock(0)) return tr("Another Editroom window is using the local MCP connection.");
        if (!server_.listen(QHostAddress::LocalHost)) return server_.errorString();

        token_ = QUuid::createUuid().toString(QUuid::WithoutBraces) + QUuid::createUuid().toString(QUuid::WithoutBraces);
        const auto path = directory.filePath("endpoint.json");
        QSaveFile file(path);
        const auto data = QJsonDocument(QJsonObject{{"port", static_cast<int>(server_.serverPort())},
                                                    {"token", token_}}).toJson(QJsonDocument::Compact);
        if (!file.open(QIODevice::WriteOnly) || !file.setPermissions(QFileDevice::ReadOwner | QFileDevice::WriteOwner)
            || file.write(data) != data.size() || !file.commit()) {
            server_.close();
            token_.clear();
            return tr("Could not write the MCP connection file.");
        }
        endpointFile_ = path;
        lock_ = std::move(lock);
        return {};
    }

    void stop() {
        server_.close();
        for (auto *socket : server_.findChildren<QTcpSocket *>()) socket->abort();
        if (!endpointFile_.isEmpty()) QFile::remove(endpointFile_);
        endpointFile_.clear();
        token_.clear();
        lock_.reset();
    }

    QString endpointFile() const { return endpointFile_; }
    Dispatch dispatch;

private:
    static constexpr int maxRequest = 1 << 20;

    void accept(QTcpSocket *socket) {
        socket->setReadBufferSize(maxRequest + 1);
        auto *deadline = new QTimer(socket);
        deadline->setSingleShot(true);
        connect(deadline, &QTimer::timeout, socket, [socket] { socket->abort(); });
        deadline->start(64000);
        connect(socket, &QTcpSocket::disconnected, socket, &QObject::deleteLater);
        QPointer<QTcpSocket> connection(socket);
        const Reply reply{connection, [connection](const QJsonObject &payload) {
            if (!connection || connection->state() != QAbstractSocket::ConnectedState) return;
            auto data = QJsonDocument(payload).toJson(QJsonDocument::Compact);
            if (data.size() >= (16 << 20)) {
                data = QJsonDocument(QJsonObject{{"error", tr("The MCP result exceeds the maximum size.")}})
                    .toJson(QJsonDocument::Compact);
            }
            connection->write(data + '\n');
            connection->disconnectFromHost();
        }};
        const auto receive = [this, socket, deadline, reply] {
            if (socket->property("dispatched").toBool()) return;
            if (socket->bytesAvailable() > maxRequest) {
                socket->setProperty("dispatched", true);
                reply({{"error", tr("The MCP request exceeds the maximum size.")}});
                return;
            }
            if (!socket->canReadLine()) return;
            socket->setProperty("dispatched", true);
            const auto body = QJsonDocument::fromJson(socket->readLine()).object();
            if (token_.isEmpty() || body.value("token").toString() != token_) {
                reply({{"error", tr("Invalid MCP connection token.")}});
                return;
            }
            const auto tool = body.value("tool").toString();
            const auto args = body.value("arguments");
            if (!dispatch || tool.isEmpty() || !args.isObject()) {
                reply({{"error", tr("Invalid MCP tool request.")}});
                return;
            }
            if (tool == "auto_edit" || tool == "download_media" || tool == "export" || tool == "get_transcript" || tool == "import_media" || tool == "look_at_media" || tool == "search_media" || tool == "set_captions" || tool == "set_effects") deadline->start(300000);
            dispatch(tool, args.toObject(), reply);
        };
        connect(socket, &QTcpSocket::readyRead, this, receive);
        receive();
    }

    QTcpServer server_;
    std::unique_ptr<QLockFile> lock_;
    QString token_;
    QString endpointFile_;
};
