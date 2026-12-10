package main

import (
	"context"
	"log/slog"
	"os"
	"time"

	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/adapters/postgresql/migrations"
	repo "github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/adapters/postgresql/sqlc"
	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/email"
	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/env"
	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/gmail"
	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/inbound"
	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/pdf"
	"github.com/Rv2003/Autonomous-3-Way-Invoice-Reconciliation-Bank-Settlement-Engine/BACKEND/internal/queue"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/jackc/pgx/v5/stdlib"
)

func main() {
	ctx := context.Background()

	logger := slog.New(slog.NewTextHandler(os.Stdout, nil))
	slog.SetDefault(logger)

	if _, err := jwtSecret(); err != nil {
		logger.Error("authentication is not configured", "error", err)
		os.Exit(1)
	}

	corsAllowedOrigins, err := parseCORSAllowedOrigins(env.GetString("CORS_ALLOWED_ORIGINS", ""))
	if err != nil {
		logger.Error("CORS is not configured correctly", "error", err)
		os.Exit(1)
	}

	cfg := config{
		addr: ":8080",
		db: dbConfig{
			dsn: env.GetString(
				"GOOSE_DBSTRING",
				"host=localhost user=invoice_app password=password123 dbname=invoice_reconciliation sslmode=disable",
			),
		},
		corsAllowedOrigins: corsAllowedOrigins,
	}
	pool, err := pgxpool.New(ctx, cfg.db.dsn)
	if err != nil {
		logger.Error(
			"failed to create database connection pool",
			"error",
			err,
		)
		os.Exit(1)
	}
	defer pool.Close()

	if err := pool.Ping(ctx); err != nil {
		logger.Error(
			"failed to connect to database",
			"error",
			err,
		)
		os.Exit(1)
	}

	logger.Info("connected to database")

	ocrQueue := queue.NewQueue(env.GetString("REDIS_ADDR", "localhost:6379"))
	queueCtx, cancelQueuePing := context.WithTimeout(ctx, 5*time.Second)
	if err := ocrQueue.Ping(queueCtx); err != nil {
		cancelQueuePing()
		logger.Error("failed to connect to Redis OCR queue", "error", err)
		_ = ocrQueue.Close()
		os.Exit(1)
	}
	cancelQueuePing()
	defer ocrQueue.Close()

	migrationDB := stdlib.OpenDBFromPool(pool)
	defer migrationDB.Close()

	if err := migrations.Up(ctx, migrationDB); err != nil {
		logger.Error(
			"failed to apply database migrations",
			"error",
			err,
		)
		os.Exit(1)
	}

	gmailClient, err := gmail.NewClient(ctx)
	if err != nil {
		logger.Warn(
			"Gmail client not initialized at startup; waiting for OAuth or credential setup",
			"error",
			err,
		)
	}

	repository := repo.New(pool)

	emailService := email.NewService(repository)

	// Register the active mailbox automatically when Gmail client is already authorized.
	if gmailClient != nil {
		mailboxAddr := env.GetString("GMAIL_MAILBOX_ADDRESS", "")
		if mailboxAddr == "" {
			if profile, profErr := gmailClient.Service().Users.GetProfile("me").Context(ctx).Do(); profErr == nil {
				mailboxAddr = profile.EmailAddress
			}
		}
		if mailboxAddr != "" {
			_, _ = emailService.CreateMailbox(ctx, repo.CreateEmailMailboxParams{
				Provider:     "gmail",
				EmailAddress: mailboxAddr,
			})
		}
	}

	pdfService := pdf.NewService(repository)
	inboundService := inbound.NewService(repository)

	emailProcessor := email.NewProcessor(
		emailService,
		gmailClient,
		pdfService,
		inboundService,
	)

	api := application{
		config:         cfg,
		db:             pool,
		gmailClient:    gmailClient,
		emailService:   emailService,
		pdfService:     pdfService,
		inboundService: inboundService,
		emailProcessor: emailProcessor,
		ocrQueue:       ocrQueue,
	}

	if err := api.run(api.mount()); err != nil {
		slog.Error(
			"Server has failed to start",
			"error",
			err,
		)
		os.Exit(1)
	}
}
