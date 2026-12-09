# Sage Pilot — Database Schemas (MySQL)

These are the MySQL databases and tables Sage Pilot can read. Always write schema-qualified names, for example `department_practice.employees`. PK = primary key, FK = foreign key.

Note: several of these are practice or sample databases. Some names contain spelling variations that are the real names (for example `emplyee_list1` and `emplyees_list`); use them exactly as written.

## Copilot_employees
**employee_list1:** employee_id (varchar, PK), first_name, last_name, email, phone, city, department, job_title (varchar), salary (decimal), hire_date (date), status (enum)

## department_practice
- **admissions:** patient_id (int, PK), admit_date (date, PK), discharge_date (date)
- **categories:** category_id (int, PK), category_name (varchar), parent_id (int, FK → categories.category_id)
- **employees:** employee_id (int, PK), name (varchar), department (varchar), salary (decimal), manager_id (int, FK → employees.employee_id)
- **employees_previous_sample:** employee_id (int, PK), name (varchar), manager_id (int, FK → employees_previous_sample.employee_id)
- **monthly_spend:** customer_id (int, PK), month (date, PK), spend (decimal)
- **monthly_usage:** customer_id (int, PK), month (date, PK), minutes (int)
- **orders:** order_id (int, PK), customer_id (int), order_date (date), total (decimal)
- **transactions:** transaction_id (int, PK), customer_id (int), branch (varchar), type (varchar), amount (decimal), txn_date (date)

## employee_reference
- **employees:** employee_id (int, PK), name (varchar), department (varchar), salary (decimal), manager_id (int, FK → employees.employee_id)
- **orders:** order_id (int, PK), customer_id (varchar), order_date (date), amount (decimal)

## emplyee_list1
- **department_prefixes:** employee_id (int), cleaned_department (longtext), department_prefix (varchar)
- **departments:** dept_name (varchar), floor_no (int), dept_head (varchar)
- **employee_list1:** EmployeeID (varchar, PK), FirstName, LastName, Email, Phone, Department, JobTitle (varchar), Salary (int), HireDate (date), Status (varchar)
- **employee_summary:** employee_name (varchar), salary (int), employment_status (varchar)
- **employees:** emp_id (int), name, department, salary, join_date, city, email, phone, rating, status (all varchar except emp_id). Messy raw data: salary and join_date are stored as text.
- **employees_messy:** emp_id (int), name (text), cleaned_name (varchar), name_length (int), department (text), salary (int), join_date (text), city (text), email (text), phone (text), phone_length (int), rating (double), status (text), dept_head (varchar)
- **missing_email_employee_names:** employee_name (varchar)
- **vw_missing_email_employee_names:** employee_name (varchar). This is a view.

## emplyees_list
- **employee_list1:** same columns as `emplyee_list1.employee_list1`
- **employees_messy:** emp_id (int), name, department (text), salary (int), join_date, city, email, phone (text), rating (double), status (text)

## schemas2
- **employee_list1:** same columns as `emplyee_list1.employee_list1`
- **employee_summary:** employee_name (varchar), salary (int), employment_status (varchar)

## Example queries
Average salary by department:
```sql
SELECT department, COUNT(*) AS employees, ROUND(AVG(salary), 0) AS avg_salary
FROM department_practice.employees
GROUP BY department
ORDER BY employees DESC;
```

Monthly transaction totals by branch:
```sql
SELECT branch, DATE_FORMAT(txn_date, '%Y-%m') AS month, SUM(amount) AS total_amount
FROM department_practice.transactions
GROUP BY branch, month
ORDER BY branch, month;
```

Employees and their managers (self-join):
```sql
SELECT e.name AS employee, m.name AS manager
FROM department_practice.employees AS e
LEFT JOIN department_practice.employees AS m ON e.manager_id = m.employee_id;
```
