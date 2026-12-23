-- =============================================================================
-- create_ro_sql_logins.sql
-- Purpose : Provision least-privilege read-only SQL Server logins/users for
--           the NuVo Agent ERP (SQL Server 2000) and QMS (SQL Server 2012+)
--           read-only query channels.
--
-- WARNING : DO NOT EXECUTE AGAINST PRODUCTION WITHOUT DBA REVIEW & APPROVAL.
--           Replace every <CHANGE_ME_STRONG_PASSWORD> placeholder with a unique
--           high-entropy password stored only in host-local protected config
--           (DPAPI / pilot-env.json / ACL-restricted credential file).
--           DO NOT commit real passwords into git.
--
-- Version compatibility summary:
--   SQL Server 2000 (8.0)  : Uses sp_addlogin, sp_grantdbaccess, sp_addrolemember,
--                            master.dbo.syslogins, dbo.sysusers, dbo.sysprotects.
--                            Does NOT support CREATE LOGIN, ALTER ROLE,
--                            CREATE USER, TRY/CATCH, or sys.server_principals.
--   SQL Server 2012+ (11+) : Uses CREATE LOGIN (CHECK_POLICY=ON), CREATE USER,
--                            ALTER ROLE ... ADD MEMBER, sys.server_principals,
--                            sys.database_principals, sys.database_permissions.
--                            (sp_addlogin / sp_grantdbaccess are deprecated.)
--
-- Rollback instructions are provided in comments at the bottom of this script.
-- =============================================================================

-- =============================================================================
-- PART A: ERP Read-Only Login (SQL Server 2000 compatible)
-- Target databases: newnuvo (primary), nuvo, maixu, hangka
-- Note: Production ERP (192.168.1.3) currently uses Named Pipe TDS 4.2
--       (mitm2_c2s.bin); switching ERP reads to erp_ro_reader requires driver
--       work separately from this script.
-- Note: Do NOT grant general read access to master/msdb unless separately
--       approved (erp-backup.ps1 reads msdb.dbo.backupset / backupmediafamily).
--       Explicitly denies dbo.xt_yh (contains plaintext operator password yhmm).
--       Leaves dbo.xt_yhqx readable because live permission checks query xt_yhqx.
-- =============================================================================

-- A.1 Create server login (run in [master])
USE [master]
GO

DECLARE @erp_ro_pwd NVARCHAR(128)
SET @erp_ro_pwd = N'<CHANGE_ME_STRONG_PASSWORD>'

IF @erp_ro_pwd = N'<CHANGE_ME_STRONG_PASSWORD>' OR LEN(@erp_ro_pwd) < 16
BEGIN
    RAISERROR('ABORT: Replace <CHANGE_ME_STRONG_PASSWORD> with a strong password (>=16 chars) before running Part A.', 16, 1)
    RETURN
END

IF NOT EXISTS (SELECT 1 FROM master.dbo.syslogins WHERE loginname = N'erp_ro_reader')
BEGIN
    -- SQL Server 2000 syntax (for SQL Server 2012+, prefer CREATE LOGIN ... WITH PASSWORD = ..., CHECK_POLICY = ON)
    EXEC master.dbo.sp_addlogin
        @loginame = N'erp_ro_reader',
        @passwd   = @erp_ro_pwd,
        @defdb    = N'newnuvo'
END
GO

-- A.2 Grant least-privilege db_datareader + deny writes/DDL/password table
--     Repeat block for each company database approved by DBA:
--     [newnuvo], [nuvo], [maixu], [hangka]

USE [newnuvo]
GO
IF EXISTS (SELECT 1 FROM master.dbo.syslogins WHERE loginname = N'erp_ro_reader')
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dbo.sysusers WHERE name = N'erp_ro_reader')
        EXEC dbo.sp_grantdbaccess @loginame = N'erp_ro_reader', @name_in_db = N'erp_ro_reader'

    EXEC dbo.sp_addrolemember N'db_datareader', N'erp_ro_reader'
    EXEC dbo.sp_addrolemember N'db_denydatawriter', N'erp_ro_reader'

    -- SQL Server 2000 explicit statement-level DDL denials
    DENY CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION,
         CREATE DEFAULT, CREATE RULE, BACKUP DATABASE, BACKUP LOG
        TO [erp_ro_reader]

    -- Block plaintext operator credential table (column yhmm).
    -- Note: if smt_ops / perm_flow later runs via erp_ro_reader and must read
    -- non-password columns (yhbh, yhmc), DBA may replace this table-level DENY
    -- with column-level: DENY SELECT ON dbo.xt_yh (yhmm) TO [erp_ro_reader]
    IF OBJECT_ID(N'dbo.xt_yh', N'U') IS NOT NULL
        DENY SELECT, INSERT, UPDATE, DELETE ON dbo.xt_yh TO [erp_ro_reader]
END
GO

USE [nuvo]
GO
IF EXISTS (SELECT 1 FROM master.dbo.syslogins WHERE loginname = N'erp_ro_reader')
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dbo.sysusers WHERE name = N'erp_ro_reader')
        EXEC dbo.sp_grantdbaccess @loginame = N'erp_ro_reader', @name_in_db = N'erp_ro_reader'

    EXEC dbo.sp_addrolemember N'db_datareader', N'erp_ro_reader'
    EXEC dbo.sp_addrolemember N'db_denydatawriter', N'erp_ro_reader'
    DENY CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION,
         CREATE DEFAULT, CREATE RULE, BACKUP DATABASE, BACKUP LOG
        TO [erp_ro_reader]
    IF OBJECT_ID(N'dbo.xt_yh', N'U') IS NOT NULL
        DENY SELECT, INSERT, UPDATE, DELETE ON dbo.xt_yh TO [erp_ro_reader]
END
GO

USE [maixu]
GO
IF EXISTS (SELECT 1 FROM master.dbo.syslogins WHERE loginname = N'erp_ro_reader')
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dbo.sysusers WHERE name = N'erp_ro_reader')
        EXEC dbo.sp_grantdbaccess @loginame = N'erp_ro_reader', @name_in_db = N'erp_ro_reader'

    EXEC dbo.sp_addrolemember N'db_datareader', N'erp_ro_reader'
    EXEC dbo.sp_addrolemember N'db_denydatawriter', N'erp_ro_reader'
    DENY CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION,
         CREATE DEFAULT, CREATE RULE, BACKUP DATABASE, BACKUP LOG
        TO [erp_ro_reader]
    IF OBJECT_ID(N'dbo.xt_yh', N'U') IS NOT NULL
        DENY SELECT, INSERT, UPDATE, DELETE ON dbo.xt_yh TO [erp_ro_reader]
END
GO

USE [hangka]
GO
IF EXISTS (SELECT 1 FROM master.dbo.syslogins WHERE loginname = N'erp_ro_reader')
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dbo.sysusers WHERE name = N'erp_ro_reader')
        EXEC dbo.sp_grantdbaccess @loginame = N'erp_ro_reader', @name_in_db = N'erp_ro_reader'

    EXEC dbo.sp_addrolemember N'db_datareader', N'erp_ro_reader'
    EXEC dbo.sp_addrolemember N'db_denydatawriter', N'erp_ro_reader'
    DENY CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION,
         CREATE DEFAULT, CREATE RULE, BACKUP DATABASE, BACKUP LOG
        TO [erp_ro_reader]
    IF OBJECT_ID(N'dbo.xt_yh', N'U') IS NOT NULL
        DENY SELECT, INSERT, UPDATE, DELETE ON dbo.xt_yh TO [erp_ro_reader]
END
GO

-- A.3 Audit query (SQL Server 2000 compatible)
USE [newnuvo]
GO
SELECT u.name AS db_user, r.name AS role_name
FROM dbo.sysmembers m
JOIN dbo.sysusers u ON m.memberuid = u.uid
JOIN dbo.sysusers r ON m.groupuid = r.uid
WHERE u.name = N'erp_ro_reader'
ORDER BY r.name
GO

SELECT OBJECT_NAME(p.id) AS object_name, u.name AS grantee, p.action, p.protecttype
FROM dbo.sysprotects p
JOIN dbo.sysusers u ON p.uid = u.uid
WHERE u.name = N'erp_ro_reader'
GO

-- =============================================================================
-- PART B: QMS Read-Only Login (SQL Server 2005+ compatible; verified on 192.168.1.153)
-- Production QMS host 192.168.1.153 runs SQL Server 2005 (9.00.1399.06) with
-- databases [kustomsql] and [nuvosql].
-- Replace <CHANGE_ME_STRONG_PASSWORD> with a unique strong password (>=16 chars).
--
-- IMPORTANT:
--   - Do NOT include CONTROL in the database-level DENY list: in SQL Server,
--     DENY CONTROL implies DENY CONNECT and DENY SELECT, locking the user out.
--   - SQL Server 2005 does not support ALTER ROLE ... ADD MEMBER; use
--     dbo.sp_addrolemember (also works on SQL Server 2005/2008; on 2012+ you
--     may use ALTER ROLE ... ADD MEMBER).
--   - Do NOT deny dbo.sys002 because the QMS query bridge checks operator rights there.
-- =============================================================================

USE [master]
GO

DECLARE @qms_ro_pwd NVARCHAR(128)
SET @qms_ro_pwd = N'<CHANGE_ME_STRONG_PASSWORD>'

IF @qms_ro_pwd = N'<CHANGE_ME_STRONG_PASSWORD>' OR LEN(@qms_ro_pwd) < 16
BEGIN
    RAISERROR('ABORT: Replace <CHANGE_ME_STRONG_PASSWORD> with a strong password (>=16 chars) before running Part B.', 16, 1);
    RETURN;
END

IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'qms_ro_reader')
BEGIN
    DECLARE @sql NVARCHAR(MAX);
    SET @sql = N'CREATE LOGIN [qms_ro_reader] WITH PASSWORD = N'
             + QUOTENAME(@qms_ro_pwd, '''')
             + N', DEFAULT_DATABASE = [kustomsql], CHECK_POLICY = ON, CHECK_EXPIRATION = OFF;';
    EXEC sys.sp_executesql @sql;
END
GO

USE [kustomsql]
GO

IF EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'qms_ro_reader')
BEGIN
    IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'qms_ro_reader')
        CREATE USER [qms_ro_reader] FOR LOGIN [qms_ro_reader];

    GRANT CONNECT TO [qms_ro_reader];
    EXEC dbo.sp_addrolemember N'db_datareader', N'qms_ro_reader';
    EXEC dbo.sp_addrolemember N'db_denydatawriter', N'qms_ro_reader';

    -- Note: intentionally omit CONTROL (DENY CONTROL implies DENY CONNECT/SELECT).
    DENY INSERT, UPDATE, DELETE, EXECUTE, ALTER, TAKE OWNERSHIP,
         CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION,
         BACKUP DATABASE, BACKUP LOG
        ON DATABASE::[kustomsql] TO [qms_ro_reader];
END
GO

USE [nuvosql]
GO

IF EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'qms_ro_reader')
BEGIN
    IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'qms_ro_reader')
        CREATE USER [qms_ro_reader] FOR LOGIN [qms_ro_reader];

    GRANT CONNECT TO [qms_ro_reader];
    EXEC dbo.sp_addrolemember N'db_datareader', N'qms_ro_reader';
    EXEC dbo.sp_addrolemember N'db_denydatawriter', N'qms_ro_reader';

    DENY INSERT, UPDATE, DELETE, EXECUTE, ALTER, TAKE OWNERSHIP,
         CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE FUNCTION,
         BACKUP DATABASE, BACKUP LOG
        ON DATABASE::[nuvosql] TO [qms_ro_reader];
END
GO

-- B.3 Audit query (SQL Server 2005+)
USE [kustomsql]
GO
SELECT dp.name AS principal_name, rp.name AS role_name
FROM sys.database_role_members drm
JOIN sys.database_principals dp ON drm.member_principal_id = dp.principal_id
JOIN sys.database_principals rp ON drm.role_principal_id = rp.principal_id
WHERE dp.name = N'qms_ro_reader'
ORDER BY rp.name;

SELECT dp.name AS grantee, p.state_desc, p.permission_name,
       p.class_desc, OBJECT_NAME(p.major_id) AS object_name
FROM sys.database_permissions p
JOIN sys.database_principals dp ON p.grantee_principal_id = dp.principal_id
WHERE dp.name = N'qms_ro_reader'
ORDER BY p.state_desc, p.permission_name;
GO

-- =============================================================================
-- ROLLBACK (run manually only if decommissioning these read-only logins)
--
-- Part A (SQL Server 2000):
--   USE [newnuvo]; EXEC dbo.sp_revokedbaccess N'erp_ro_reader';
--   USE [nuvo];    EXEC dbo.sp_revokedbaccess N'erp_ro_reader';
--   USE [maixu];   EXEC dbo.sp_revokedbaccess N'erp_ro_reader';
--   USE [hangka];  EXEC dbo.sp_revokedbaccess N'erp_ro_reader';
--   USE [master];  EXEC master.dbo.sp_droplogin N'erp_ro_reader';
--
-- Part B (SQL Server 2005+):
--   USE [kustomsql]; DROP USER [qms_ro_reader];
--   USE [nuvosql];   DROP USER [qms_ro_reader];
--   USE [master];    DROP LOGIN [qms_ro_reader];
-- =============================================================================
