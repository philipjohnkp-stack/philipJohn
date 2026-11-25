-- Star schema for the Sage Pilot Power BI semantic model (Azure SQL Database / T-SQL).
-- Load the Parquet "analytics zone" into these tables with Azure Data Factory, or point Power BI
-- directly at the Parquet files for large facts (Direct Lake / Import).

CREATE TABLE dbo.DimDate (
    DateKey INT NOT NULL PRIMARY KEY,            -- yyyymmdd
    [Date] DATE NOT NULL, [Year] INT NOT NULL, [Quarter] INT NOT NULL,
    [Month] INT NOT NULL, MonthName NVARCHAR(12) NOT NULL, FiscalYear INT NOT NULL
);
CREATE TABLE dbo.DimRegion (
    RegionKey INT IDENTITY PRIMARY KEY, Country NVARCHAR(60) NOT NULL,
    Province NVARCHAR(60) NOT NULL, City NVARCHAR(80) NULL
);
CREATE TABLE dbo.DimCustomer (
    CustomerKey INT IDENTITY PRIMARY KEY, CustomerId NVARCHAR(40) NOT NULL UNIQUE,
    CustomerName NVARCHAR(120) NOT NULL, Segment NVARCHAR(40) NULL,
    RegionKey INT NULL REFERENCES dbo.DimRegion(RegionKey), FirstPurchaseDate DATE NULL
);
CREATE TABLE dbo.DimProduct (
    ProductKey INT IDENTITY PRIMARY KEY, ProductId NVARCHAR(40) NOT NULL UNIQUE,
    ProductName NVARCHAR(120) NOT NULL, Category NVARCHAR(60) NULL, UnitCost DECIMAL(18,2) NULL
);
CREATE TABLE dbo.DimEmployee (
    EmployeeKey INT IDENTITY PRIMARY KEY, EmployeeId NVARCHAR(40) NOT NULL UNIQUE,
    EmployeeName NVARCHAR(120) NOT NULL, Department NVARCHAR(60) NULL,
    RegionKey INT NULL REFERENCES dbo.DimRegion(RegionKey)
);

CREATE TABLE dbo.FactSales (
    SalesKey BIGINT IDENTITY PRIMARY KEY, DateKey INT NOT NULL REFERENCES dbo.DimDate(DateKey),
    CustomerKey INT NOT NULL REFERENCES dbo.DimCustomer(CustomerKey),
    ProductKey INT NOT NULL REFERENCES dbo.DimProduct(ProductKey),
    EmployeeKey INT NULL REFERENCES dbo.DimEmployee(EmployeeKey),
    RegionKey INT NOT NULL REFERENCES dbo.DimRegion(RegionKey),
    Quantity INT NOT NULL, SalesAmount DECIMAL(18,2) NOT NULL, CostAmount DECIMAL(18,2) NOT NULL
);
CREATE TABLE dbo.FactInvoices (
    InvoiceKey BIGINT IDENTITY PRIMARY KEY, InvoiceNumber NVARCHAR(40) NOT NULL,
    DateKey INT NOT NULL REFERENCES dbo.DimDate(DateKey), DueDateKey INT NOT NULL REFERENCES dbo.DimDate(DateKey),
    CustomerKey INT NOT NULL REFERENCES dbo.DimCustomer(CustomerKey), RegionKey INT NOT NULL REFERENCES dbo.DimRegion(RegionKey),
    InvoiceAmount DECIMAL(18,2) NOT NULL
);
CREATE TABLE dbo.FactPayments (
    PaymentKey BIGINT IDENTITY PRIMARY KEY, InvoiceKey BIGINT NOT NULL REFERENCES dbo.FactInvoices(InvoiceKey),
    DateKey INT NOT NULL REFERENCES dbo.DimDate(DateKey), CustomerKey INT NOT NULL REFERENCES dbo.DimCustomer(CustomerKey),
    PaymentAmount DECIMAL(18,2) NOT NULL
);
CREATE TABLE dbo.FactTransactions (
    TransactionKey BIGINT IDENTITY PRIMARY KEY, DateKey INT NOT NULL REFERENCES dbo.DimDate(DateKey),
    CustomerKey INT NOT NULL REFERENCES dbo.DimCustomer(CustomerKey), RegionKey INT NOT NULL REFERENCES dbo.DimRegion(RegionKey),
    Amount DECIMAL(18,2) NOT NULL, Category NVARCHAR(60) NULL
);

-- Row-level security: which regions each user may see (matched to USERPRINCIPALNAME() in Power BI).
CREATE TABLE dbo.SecurityMapping (
    UserPrincipalName NVARCHAR(200) NOT NULL, RegionKey INT NOT NULL REFERENCES dbo.DimRegion(RegionKey),
    PRIMARY KEY (UserPrincipalName, RegionKey)
);

CREATE INDEX IX_FactSales_Date ON dbo.FactSales(DateKey) INCLUDE (SalesAmount, CostAmount);
CREATE INDEX IX_FactTransactions_Date ON dbo.FactTransactions(DateKey) INCLUDE (Amount);
