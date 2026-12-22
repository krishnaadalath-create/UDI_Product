"""Builds demo-data/db/demo_hr.db: a small, realistic HR + projects database (SQLite) for trying and testing UDI's database connections.

    python demo-data/make_demo_db.py          (re-running rebuilds the file from scratch; the data is fixed, so results are repeatable)

SOURCE side   Employees, Departments, Grades, Locations, Job_Titles, Projects, Project_Assignments, Timesheets, Leave_Requests, Salary_History,
              Skills, Employee_Skills, Performance_Reviews, Benefit_Plans, Employee_Benefits  + views (V_Active_Employees, V_Employee_Directory, ...)
TARGET side   Stg_Employees, Dw_Dim_Employee, Dw_Fact_Timesheet, Dw_Project_Summary  (empty: for DB -> DB and file -> DB loads)
Table and column names are deliberately varied and realistic, so column drop-downs have something real to search."""
import datetime as dt
import os
import random
import sqlite3
import sys

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "db", "demo_hr.db")
random.seed(42)
if os.path.exists(OUT):
    os.remove(OUT)
os.makedirs(os.path.dirname(OUT), exist_ok=True)
c = sqlite3.connect(OUT)

c.executescript("""
create table Locations (location_id integer primary key, location_code varchar(10) not null unique, city varchar(40) not null, country_code varchar(2) not null, time_zone varchar(40));
create table Grades (grade_id integer primary key, grade_code varchar(5) not null unique, grade_name varchar(40) not null, min_salary numeric(10,2) not null, max_salary numeric(10,2) not null);
create table Job_Titles (job_title_id integer primary key, job_title varchar(60) not null, job_family varchar(30), default_grade_id integer references Grades(grade_id));
create table Departments (department_id integer primary key, department_code varchar(10) not null unique, department_name varchar(60) not null, cost_center varchar(10), location_id integer references Locations(location_id), manager_employee_id integer);
create table Employees (
  employee_id integer primary key, employee_number varchar(10) not null unique, first_name varchar(40) not null, last_name varchar(40) not null, email_address varchar(80),
  hire_date date not null, termination_date date, job_title_id integer references Job_Titles(job_title_id), grade_id integer references Grades(grade_id),
  department_id integer references Departments(department_id), manager_id integer references Employees(employee_id), annual_salary numeric(10,2),
  employment_status varchar(12) not null default 'ACTIVE', is_full_time boolean not null default 1);
create table Projects (project_id integer primary key, project_code varchar(12) not null unique, project_name varchar(80) not null, project_status varchar(12) not null, start_date date, end_date date,
  budget_amount numeric(12,2), department_id integer references Departments(department_id), project_manager_id integer references Employees(employee_id));
create table Project_Assignments (assignment_id integer primary key, project_id integer not null references Projects(project_id), employee_id integer not null references Employees(employee_id),
  assignment_role varchar(30) not null, allocation_pct integer not null, assignment_start date not null, assignment_end date, unique (project_id, employee_id));
create table Timesheets (timesheet_id integer primary key, employee_id integer not null references Employees(employee_id), project_id integer not null references Projects(project_id),
  work_date date not null, hours_worked numeric(4,2) not null, is_billable boolean not null default 1, approval_status varchar(10) not null default 'APPROVED');
create table Leave_Requests (leave_request_id integer primary key, employee_id integer not null references Employees(employee_id), leave_type varchar(20) not null, leave_start date not null, leave_end date not null, request_status varchar(10) not null);
create table Salary_History (salary_history_id integer primary key, employee_id integer not null references Employees(employee_id), effective_date date not null, previous_salary numeric(10,2), new_salary numeric(10,2) not null, change_reason varchar(40));
create table Skills (skill_id integer primary key, skill_name varchar(40) not null unique, skill_category varchar(20));
create table Employee_Skills (employee_id integer not null references Employees(employee_id), skill_id integer not null references Skills(skill_id), proficiency_level integer not null, primary key (employee_id, skill_id));
create table Performance_Reviews (review_id integer primary key, employee_id integer not null references Employees(employee_id), review_year integer not null, rating_score numeric(3,1), reviewer_id integer references Employees(employee_id), review_comments varchar(200));
create table Benefit_Plans (plan_id integer primary key, plan_code varchar(10) not null unique, plan_name varchar(60) not null, plan_type varchar(15), employer_contribution_pct numeric(5,2));
create table Employee_Benefits (employee_id integer not null references Employees(employee_id), plan_id integer not null references Benefit_Plans(plan_id), enrollment_date date not null, primary key (employee_id, plan_id));

-- target side: empty tables for loads
create table Stg_Employees (employee_number varchar(10), full_name varchar(90), email_address varchar(80), hire_date date, department_code varchar(10), grade_code varchar(5), annual_salary numeric(10,2), load_batch varchar(20));
create table Dw_Dim_Employee (employee_key integer primary key, employee_number varchar(10) not null unique, full_name varchar(90) not null, department_name varchar(60), grade_name varchar(40), job_title varchar(60), hire_date date, annual_salary numeric(10,2), is_active boolean);
create table Dw_Fact_Timesheet (timesheet_key integer primary key, employee_number varchar(10) not null, project_code varchar(12) not null, work_date date not null, hours_worked numeric(4,2) not null, is_billable boolean);
create table Dw_Project_Summary (project_code varchar(12) primary key, project_name varchar(80), total_hours numeric(10,2), assigned_headcount integer, budget_amount numeric(12,2));
""")

locs = [(1, "LON", "London", "GB", "Europe/London"), (2, "NYC", "New York", "US", "America/New_York"), (3, "BLR", "Bengaluru", "IN", "Asia/Kolkata"), (4, "BER", "Berlin", "DE", "Europe/Berlin")]
c.executemany("insert into Locations values (?,?,?,?,?)", locs)
grades = [(1, "G1", "Associate", 28000, 42000), (2, "G2", "Analyst", 40000, 60000), (3, "G3", "Senior Analyst", 55000, 80000), (4, "G4", "Lead", 75000, 105000),
          (5, "G5", "Manager", 95000, 130000), (6, "G6", "Senior Manager", 120000, 160000), (7, "G7", "Director", 150000, 210000), (8, "G8", "Vice President", 190000, 280000)]
c.executemany("insert into Grades values (?,?,?,?,?)", grades)
titles = [(1, "Software Engineer", "Engineering", 2), (2, "Senior Software Engineer", "Engineering", 3), (3, "Engineering Manager", "Engineering", 5), (4, "Data Analyst", "Analytics", 2),
          (5, "Finance Analyst", "Finance", 2), (6, "Accountant", "Finance", 3), (7, "HR Business Partner", "People", 4), (8, "Recruiter", "People", 2),
          (9, "Sales Executive", "Sales", 2), (10, "Sales Manager", "Sales", 5), (11, "Project Manager", "Delivery", 5), (12, "QA Engineer", "Engineering", 2), (13, "Director of Engineering", "Engineering", 7)]
c.executemany("insert into Job_Titles values (?,?,?,?)", titles)
depts = [(1, "ENG", "Engineering", "CC100", 3, None), (2, "FIN", "Finance", "CC200", 1, None), (3, "HR", "Human Resources", "CC300", 1, None),
         (4, "SAL", "Sales", "CC400", 2, None), (5, "OPS", "Operations", "CC500", 4, None), (6, "ANA", "Analytics", "CC600", 3, None)]
c.executemany("insert into Departments values (?,?,?,?,?,?)", depts)

first = ["Aarav", "Maya", "Liam", "Sofia", "Noah", "Priya", "Oliver", "Chen", "Elena", "Rahul", "Grace", "Mateo", "Hannah", "Kofi", "Isla", "Arjun", "Zoe", "Omar", "Lucia", "Ethan", "Nina", "Daniel", "Anika", "Felix"]
last = ["Sharma", "Patel", "Smith", "Garcia", "Mueller", "Nguyen", "Brown", "Okafor", "Rossi", "Kumar", "Johnson", "Schmidt", "Lopez", "Khan", "Taylor", "Iyer", "Wilson", "Haddad", "Costa", "Meyer", "Singh", "Clark", "Reddy", "Weber"]
dept_titles = {1: [1, 2, 3, 12, 13], 2: [5, 6], 3: [7, 8], 4: [9, 10], 5: [11, 6], 6: [4, 2]}
tgrade = {t[0]: t[3] for t in titles}
emps = []
for i in range(1, 25):
    d = (i - 1) % 6 + 1
    t = random.choice(dept_titles[d])
    g = tgrade[t] + (1 if random.random() < 0.25 and tgrade[t] < 7 else 0)
    lo, hi = grades[g - 1][3], grades[g - 1][4]
    hire = dt.date(2015, 1, 1) + dt.timedelta(days=random.randint(0, 3650))
    term = hire + dt.timedelta(days=random.randint(400, 1500)) if i in (7, 19) else None
    emps.append((i, f"E{1000 + i}", first[i - 1], last[i - 1], f"{first[i - 1].lower()}.{last[i - 1].lower()}@example.com", hire.isoformat(), term.isoformat() if term else None,
                 t, g, d, None, round(random.uniform(lo, hi), 2), "TERMINATED" if term else "ACTIVE", 0 if i in (11, 22) else 1))
heads = {1: 3, 2: 5, 3: 7 if False else 9, 4: 4, 5: 11, 6: 6}  # one head per department: the first employee found in it
for d in range(1, 7):
    heads[d] = next(e[0] for e in emps if e[9] == d and e[12] == "ACTIVE")
emps = [(*e[:10], heads[e[9]] if e[0] != heads[e[9]] else None, *e[11:]) for e in emps]
c.executemany("insert into Employees values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", emps)
for d, h in heads.items():
    c.execute("update Departments set manager_employee_id = ? where department_id = ?", (h, d))

projects = [(1, "PRJ-ERP-01", "ERP Modernisation", "ACTIVE", "2025-01-06", "2026-06-30", 850000, 1), (2, "PRJ-DWH-02", "Data Warehouse Rebuild", "ACTIVE", "2025-03-03", "2026-03-31", 420000, 6),
            (3, "PRJ-HRS-03", "HR Self-Service Portal", "COMPLETE", "2024-02-01", "2024-11-29", 180000, 3), (4, "PRJ-FIN-04", "Month-End Close Automation", "ACTIVE", "2025-06-02", "2026-01-30", 260000, 2),
            (5, "PRJ-CRM-05", "CRM Integration", "PLANNED", "2026-02-02", "2026-09-30", 310000, 4), (6, "PRJ-OPS-06", "Warehouse Optimisation", "ON_HOLD", "2025-04-07", None, 150000, 5),
            (7, "PRJ-MOB-07", "Mobile Sales App", "ACTIVE", "2025-09-01", "2026-05-29", 390000, 4), (8, "PRJ-SEC-08", "Security Hardening", "COMPLETE", "2024-06-03", "2025-02-28", 95000, 1)]
c.executemany("insert into Projects (project_id, project_code, project_name, project_status, start_date, end_date, budget_amount, department_id) values (?,?,?,?,?,?,?,?)", projects)
for pid, d in [(p[0], p[7]) for p in projects]:
    c.execute("update Projects set project_manager_id = ? where project_id = ?", (heads[d], pid))

roles = ["Developer", "Analyst", "Tester", "Business Lead", "Architect", "Coordinator"]
aid, pairs = 1, set()
for p in projects:
    for e in random.sample([x for x in emps if x[12] == "ACTIVE"], random.randint(4, 8)):
        if (p[0], e[0]) in pairs:
            continue
        pairs.add((p[0], e[0]))
        c.execute("insert into Project_Assignments values (?,?,?,?,?,?,?)", (aid, p[0], e[0], random.choice(roles), random.choice([20, 25, 40, 50, 60, 80, 100]), p[4], p[5]))
        aid += 1
tid = 1
for pid, eid in sorted(pairs):
    for k in range(random.randint(3, 8)):
        day = dt.date(2025, 9, 1) + dt.timedelta(days=random.randint(0, 80))
        if day.weekday() >= 5:
            continue
        c.execute("insert into Timesheets values (?,?,?,?,?,?,?)", (tid, eid, pid, day.isoformat(), random.choice([2, 4, 6, 7.5, 8]), random.choice([1, 1, 1, 0]), random.choice(["APPROVED"] * 4 + ["SUBMITTED"])))
        tid += 1
for i in range(1, 15):
    s = dt.date(2025, 1, 6) + dt.timedelta(days=random.randint(0, 300))
    c.execute("insert into Leave_Requests values (?,?,?,?,?,?)", (i, random.randint(1, 24), random.choice(["ANNUAL", "SICK", "PARENTAL", "UNPAID"]), s.isoformat(), (s + dt.timedelta(days=random.randint(0, 9))).isoformat(), random.choice(["APPROVED", "APPROVED", "PENDING", "REJECTED"])))
for i, e in enumerate(emps[:16], 1):
    c.execute("insert into Salary_History values (?,?,?,?,?,?)", (i, e[0], "2024-04-01", round(e[11] * 0.94, 2), e[11], random.choice(["ANNUAL_REVIEW", "PROMOTION", "MARKET_ADJUSTMENT"])))
skills = [(1, "SQL", "Data"), (2, "Python", "Engineering"), (3, "Java", "Engineering"), (4, "Project Management", "Delivery"), (5, "Financial Modelling", "Finance"), (6, "Recruiting", "People"), (7, "Negotiation", "Sales"), (8, "Data Visualisation", "Data")]
c.executemany("insert into Skills values (?,?,?)", skills)
for e in emps:
    for s in random.sample(skills, 3):
        c.execute("insert into Employee_Skills values (?,?,?)", (e[0], s[0], random.randint(1, 5)))
for i in range(1, 31):
    c.execute("insert into Performance_Reviews values (?,?,?,?,?,?)", (i, random.randint(1, 24), random.choice([2023, 2024]), round(random.uniform(2.5, 5.0), 1), random.randint(1, 6), random.choice(["Exceeds expectations", "Meets expectations", "Strong delivery on key projects", "Needs more focus on documentation"])))
plans = [(1, "MED-STD", "Medical Standard", "HEALTH", 70), (2, "MED-PLUS", "Medical Plus", "HEALTH", 55), (3, "DENT", "Dental Care", "DENTAL", 80), (4, "PEN-5", "Pension 5%", "PENSION", 100), (5, "LIFE", "Life Cover", "INSURANCE", 100)]
c.executemany("insert into Benefit_Plans values (?,?,?,?,?)", plans)
for e in emps:
    for p in random.sample(plans, 2):
        c.execute("insert into Employee_Benefits values (?,?,?)", (e[0], p[0], e[5]))

c.executescript("""
create view V_Active_Employees as select employee_id, employee_number, first_name, last_name, email_address, hire_date, department_id, grade_id, annual_salary from Employees where employment_status = 'ACTIVE';
create view V_Employee_Directory as select e.employee_number, e.first_name || ' ' || e.last_name as full_name, e.email_address, jt.job_title, d.department_name, l.city as work_city, g.grade_name, m.first_name || ' ' || m.last_name as manager_name
  from Employees e join Departments d on d.department_id = e.department_id join Locations l on l.location_id = d.location_id join Grades g on g.grade_id = e.grade_id
  join Job_Titles jt on jt.job_title_id = e.job_title_id left join Employees m on m.employee_id = e.manager_id where e.employment_status = 'ACTIVE';
create view V_Department_Headcount as select d.department_code, d.department_name, count(e.employee_id) as headcount, round(avg(e.annual_salary), 2) as avg_salary
  from Departments d left join Employees e on e.department_id = d.department_id and e.employment_status = 'ACTIVE' group by d.department_code, d.department_name;
create view V_Project_Staffing as select p.project_code, p.project_name, e.employee_number, e.first_name || ' ' || e.last_name as employee_name, pa.assignment_role, pa.allocation_pct
  from Project_Assignments pa join Projects p on p.project_id = pa.project_id join Employees e on e.employee_id = pa.employee_id;
create view V_Open_Projects as select project_id, project_code, project_name, project_status, start_date, end_date, budget_amount from Projects where project_status in ('ACTIVE', 'PLANNED');
create view V_Timesheet_Hours_By_Project as select p.project_code, p.project_name, sum(t.hours_worked) as total_hours, sum(case when t.is_billable = 1 then t.hours_worked else 0 end) as billable_hours
  from Timesheets t join Projects p on p.project_id = t.project_id group by p.project_code, p.project_name;
create view V_Salary_Bands as select g.grade_code, g.grade_name, g.min_salary, g.max_salary, count(e.employee_id) as employees_in_grade from Grades g left join Employees e on e.grade_id = g.grade_id group by g.grade_code, g.grade_name, g.min_salary, g.max_salary;
""")
c.commit()
tables = [r[0] for r in c.execute("select name from sqlite_master where type='table' order by name")]
print("built", os.path.abspath(OUT))
print(len(tables), "tables:", ", ".join(f"{t}({c.execute(f'select count(*) from {t}').fetchone()[0]})" for t in tables))
print("views:", ", ".join(r[0] for r in c.execute("select name from sqlite_master where type='view' order by name")))
c.close()
