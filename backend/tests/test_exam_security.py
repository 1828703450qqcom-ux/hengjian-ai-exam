import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.deps import create_token
from app.models import Course, Exam, ExamParticipant, Paper, PaperQuestion, Question, StudentAnswer, User
from app.routers import exams, questions


class ExamAndQuestionSecurityTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.SessionLocal = sessionmaker(bind=engine)

        app = FastAPI()
        app.include_router(questions.router)
        app.include_router(exams.router)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        with self.SessionLocal() as db:
            teacher = User(username="t1", name="王老师", role="teacher", status="active")
            teacher.set_password("pass123")
            enrolled_student = User(username="s1", name="已报名学生", role="student", status="active")
            enrolled_student.set_password("pass123")
            outsider_student = User(username="s2", name="未报名学生", role="student", status="active")
            outsider_student.set_password("pass123")
            db.add_all([teacher, enrolled_student, outsider_student])
            db.flush()

            course = Course(code="CS201", name="数据结构", teacher_id=teacher.id)
            db.add(course)
            db.flush()

            question = Question(
                course_id=course.id,
                type="single_choice",
                subject="二叉树",
                stem="二叉树先序遍历的首个访问节点是？",
                options=[{"key": "A", "text": "根节点"}, {"key": "B", "text": "左叶子"}],
                answer="A",
                analysis="先序遍历顺序为根-左-右",
                scoring_rubric={"exact": 10},
            )
            paper = Paper(course_id=course.id, title="数据结构期中卷", total_score=10.0)
            db.add_all([question, paper])
            db.flush()

            db.add(PaperQuestion(paper_id=paper.id, question_id=question.id, order_index=1, score=10.0))
            exam = Exam(course_id=course.id, paper_id=paper.id, title="数据结构期中", status="published")
            db.add(exam)
            db.flush()

            db.add(ExamParticipant(exam_id=exam.id, user_id=enrolled_student.id))
            db.commit()

            self.teacher_token = create_token(teacher)
            self.enrolled_token = create_token(enrolled_student)
            self.outsider_token = create_token(outsider_student)
            self.exam_id = exam.id
            self.question_id = question.id

    def _auth(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def test_student_question_list_redacts_answers_and_rubrics(self):
        student_resp = self.client.get("/api/questions", headers=self._auth(self.enrolled_token))
        self.assertEqual(student_resp.status_code, 200)
        q_student = student_resp.json()["items"][0]
        self.assertEqual(q_student["answer"], "")
        self.assertEqual(q_student["analysis"], "")
        self.assertEqual(q_student["scoring_rubric"], {})

        teacher_resp = self.client.get("/api/questions", headers=self._auth(self.teacher_token))
        self.assertEqual(teacher_resp.status_code, 200)
        q_teacher = teacher_resp.json()["items"][0]
        self.assertEqual(q_teacher["answer"], "A")
        self.assertEqual(q_teacher["scoring_rubric"], {"exact": 10})

    def test_enrollment_required_post_submit_locked_and_session_idor_blocked(self):
        # Unenrolled student cannot start exam
        unenrolled = self.client.post(
            f"/api/exams/{self.exam_id}/start",
            headers=self._auth(self.outsider_token),
        )
        self.assertEqual(unenrolled.status_code, 403)

        # Enrolled student starts exam
        started = self.client.post(
            f"/api/exams/{self.exam_id}/start",
            headers=self._auth(self.enrolled_token),
        )
        self.assertEqual(started.status_code, 200)
        sid = started.json()["session_id"]

        # Another student cannot inspect this session (IDOR)
        idor_get = self.client.get(
            f"/api/exams/session/{sid}",
            headers=self._auth(self.outsider_token),
        )
        self.assertEqual(idor_get.status_code, 403)

        # First submission succeeds
        first_submit = self.client.post(
            f"/api/exams/session/{sid}/submit",
            json={"answers": [{"question_id": self.question_id, "answer": "B"}]},
            headers=self._auth(self.enrolled_token),
        )
        self.assertEqual(first_submit.status_code, 200)

        # Second submission rejected and answer preserved
        resubmit = self.client.post(
            f"/api/exams/session/{sid}/submit",
            json={"answers": [{"question_id": self.question_id, "answer": "A"}]},
            headers=self._auth(self.enrolled_token),
        )
        self.assertEqual(resubmit.status_code, 400)
        with self.SessionLocal() as db:
            sa = db.query(StudentAnswer).filter_by(session_id=sid, question_id=self.question_id).one()
            self.assertEqual(sa.answer, "B")

    def test_paper_preview_teacher_only_and_uses_valid_columns(self):
        student_resp = self.client.get(
            f"/api/exams/{self.exam_id}/paper-preview",
            headers=self._auth(self.enrolled_token),
        )
        self.assertEqual(student_resp.status_code, 403)

        teacher_resp = self.client.get(
            f"/api/exams/{self.exam_id}/paper-preview",
            headers=self._auth(self.teacher_token),
        )
        self.assertEqual(teacher_resp.status_code, 200)
        body = teacher_resp.json()
        self.assertEqual(body["total_questions"], 1)
        self.assertEqual(body["questions"][0]["order"], 1)
        self.assertEqual(body["questions"][0]["knowledge_point"], "二叉树")


if __name__ == "__main__":
    unittest.main()
